from datetime import datetime
import threading
import time

import os
from dotenv import load_dotenv

# Carregar variáveis de ambiente do arquivo .env
load_dotenv()
from fastapi import Depends, FastAPI, Request, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from sqlalchemy.orm import Session
from sqlalchemy import inspect, text
from typing import Optional, List

from auth import get_current_user
from database import Base, engine, get_db, SessionLocal
from models import PDVProduct, User, FastFoodRestaurant, RestaurantTable
from routers.categories import router as categories_router
from routers.sky_pdv_router import router as sky_pdv_router
from routers.manager import router as manager_router
from routers.methods._payment import router as payment_methods_router
from controllers import controller
from routers.realtime import router as realtime_router
import schemas

import models  # noqa: F401

def _build_cors_origins():
    raw = os.getenv("CORS_ORIGINS", "").strip()
    if raw:
        return [o.strip() for o in raw.split(",") if o.strip()]
    return [
        "http://localhost:3000",
        "http://localhost:5173",
        "http://127.0.0.1:3000",
        "http://127.0.0.1:5173",
        "https://skypdv.bluesparkmz.com",
        "https://skypdv.skyvenda.com",
        "https://skypdvmz.bluesparkmz.com",
        "https://skypdv.vercel.app",
    ]


Base.metadata.create_all(bind=engine)

app = FastAPI(
    title="SkyPDV API",
    version="0.1.0",
    description="Backend independente do SkyPDV com autenticacao via BlueSpark Accounts.",
)

_static_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
if os.path.isdir(_static_dir):
    app.mount("/static", StaticFiles(directory=_static_dir), name="static")

_cash_register_worker_started = False


def _ensure_account_columns():
    try:
        with engine.begin() as conn:
            inspector = inspect(conn)
            if "pdv_accounts" not in inspector.get_table_names():
                return
            existing = {col["name"] for col in inspector.get_columns("pdv_accounts")}
            if "amount_paid" not in existing:
                conn.execute(
                    text(
                        "ALTER TABLE pdv_accounts "
                        "ADD COLUMN amount_paid NUMERIC(14,2) NOT NULL DEFAULT 0.00"
                    )
                )
            if "change_amount" not in existing:
                conn.execute(
                    text(
                        "ALTER TABLE pdv_accounts "
                        "ADD COLUMN change_amount NUMERIC(14,2) NOT NULL DEFAULT 0.00"
                    )
                )
            if "change_status" not in existing:
                conn.execute(
                    text(
                        "ALTER TABLE pdv_accounts "
                        "ADD COLUMN change_status VARCHAR(20) NOT NULL DEFAULT 'not_given'"
                    )
                )
    except Exception as exc:
        print(f"Account columns migration error: {exc}")


def _ensure_billing_parent_column():
    """Cobrança agrupada: lojas filhas apontam para a empresa principal."""
    try:
        with engine.begin() as conn:
            inspector = inspect(conn)
            if "pdv_terminals" not in inspector.get_table_names():
                return
            existing = {col["name"] for col in inspector.get_columns("pdv_terminals")}
            if "billing_parent_terminal_id" not in existing:
                conn.execute(
                    text(
                        "ALTER TABLE pdv_terminals "
                        "ADD COLUMN billing_parent_terminal_id INTEGER"
                    )
                )
                if conn.dialect.name == "postgresql":
                    conn.execute(
                        text(
                            "ALTER TABLE pdv_terminals "
                            "ADD CONSTRAINT fk_pdv_terminals_billing_parent "
                            "FOREIGN KEY (billing_parent_terminal_id) "
                            "REFERENCES pdv_terminals(id) ON DELETE SET NULL"
                        )
                    )
                    conn.execute(
                        text(
                            "CREATE INDEX IF NOT EXISTS ix_pdv_terminals_billing_parent "
                            "ON pdv_terminals (billing_parent_terminal_id)"
                        )
                    )
    except Exception as exc:
        print(f"Billing parent column migration error: {exc}")


def _ensure_outflow_schema():
    try:
        with engine.begin() as conn:
            inspector = inspect(conn)
            tables = inspector.get_table_names()
            if "pdv_cash_registers" in tables:
                existing = {col["name"] for col in inspector.get_columns("pdv_cash_registers")}
                if "total_withdrawals" not in existing:
                    conn.execute(
                        text(
                            "ALTER TABLE pdv_cash_registers "
                            "ADD COLUMN total_withdrawals NUMERIC(14,2) NOT NULL DEFAULT 0.00"
                        )
                    )
            if "pdv_outflows" not in tables:
                Base.metadata.create_all(bind=conn, tables=[models.PDVOutflow.__table__])
    except Exception as exc:
        print(f"Outflow schema migration error: {exc}")


def _ensure_report_indexes():
    """Índices das consultas mais usadas pelos relatórios por período."""
    statements = (
        "CREATE INDEX IF NOT EXISTS ix_pdv_sales_terminal_status_created "
        "ON pdv_sales (terminal_id, status, created_at)",
        "CREATE INDEX IF NOT EXISTS ix_pdv_sale_items_sale_product "
        "ON pdv_sale_items (sale_id, product_id)",
        "CREATE INDEX IF NOT EXISTS ix_pdv_outflows_terminal_active_created "
        "ON pdv_outflows (terminal_id, is_active, created_at)",
        "CREATE INDEX IF NOT EXISTS ix_pdv_service_orders_terminal_status_created "
        "ON pdv_service_orders (terminal_id, status, created_at)",
    )
    try:
        with engine.begin() as conn:
            for statement in statements:
                conn.execute(text(statement))
    except Exception as exc:
        print(f"Report index migration error: {exc}")


def _ensure_sale_payment_method_relation():
    """Keep sales compatible with company-defined payment method names."""
    try:
        with engine.begin() as conn:
            inspector = inspect(conn)
            if "pdv_sales" not in inspector.get_table_names():
                return
            columns = {column["name"] for column in inspector.get_columns("pdv_sales")}
            if "payment_method_id" not in columns:
                conn.execute(text("ALTER TABLE pdv_sales ADD COLUMN payment_method_id INTEGER"))

            # Older PostgreSQL deployments used the `paymentmethod` enum here.
            # A company can now create methods with arbitrary names, so retain
            # existing values and convert the historical enum to text.
            if conn.dialect.name == "postgresql":
                column_type = conn.execute(
                    text(
                        "SELECT data_type FROM information_schema.columns "
                        "WHERE table_schema = current_schema() "
                        "AND table_name = 'pdv_sales' AND column_name = 'payment_method'"
                    )
                ).scalar_one_or_none()
                if column_type == "USER-DEFINED":
                    conn.execute(text("ALTER TABLE pdv_sales ALTER COLUMN payment_method DROP DEFAULT"))
                    conn.execute(
                        text(
                            "ALTER TABLE pdv_sales ALTER COLUMN payment_method "
                            "TYPE VARCHAR(100) USING payment_method::text"
                        )
                    )
    except Exception as exc:
        print(f"Sale payment method migration error: {exc}")


def _ensure_service_payment_method_relation():
    try:
        with engine.begin() as conn:
            inspector = inspect(conn)
            if "pdv_service_orders" not in inspector.get_table_names():
                return
            columns = {column["name"] for column in inspector.get_columns("pdv_service_orders")}
            if "payment_method_id" not in columns:
                conn.execute(text("ALTER TABLE pdv_service_orders ADD COLUMN payment_method_id INTEGER"))

            if conn.dialect.name == "postgresql":
                column_type = conn.execute(
                    text(
                        "SELECT data_type FROM information_schema.columns "
                        "WHERE table_schema = current_schema() "
                        "AND table_name = 'pdv_service_orders' AND column_name = 'payment_method'"
                    )
                ).scalar_one_or_none()
                if column_type == "USER-DEFINED":
                    conn.execute(text("ALTER TABLE pdv_service_orders ALTER COLUMN payment_method DROP DEFAULT"))
                    conn.execute(
                        text(
                            "ALTER TABLE pdv_service_orders ALTER COLUMN payment_method "
                            "TYPE VARCHAR(100) USING payment_method::text"
                        )
                    )
    except Exception as exc:
        print(f"Service payment method migration error: {exc}")


def _cash_register_expiry_worker():
    while True:
        db = SessionLocal()
        try:
            controller.close_expired_registers(db)
            controller.ensure_monthly_tax_records(db)
            controller.process_monthly_subscriptions(db)
        except Exception as exc:
            print(f"Cash register expiry worker error: {exc}")
        finally:
            db.close()
        time.sleep(60)

app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"https?://.*",
    allow_origins=_build_cors_origins(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    max_age=86400,
)


@app.on_event("startup")
def start_cash_register_expiry_worker():
    global _cash_register_worker_started
    if _cash_register_worker_started:
        return
    _ensure_account_columns()
    _ensure_billing_parent_column()
    _ensure_outflow_schema()
    _ensure_report_indexes()
    _ensure_sale_payment_method_relation()
    _ensure_service_payment_method_relation()
    db = SessionLocal()
    try:
        controller.ensure_monthly_tax_records(db)
        controller.process_monthly_subscriptions(db)
    except Exception as exc:
        print(f"Initial monthly tax sync error: {exc}")
    finally:
        db.close()
    worker = threading.Thread(target=_cash_register_expiry_worker, name="cash-register-expiry-worker", daemon=True)
    worker.start()
    _cash_register_worker_started = True


@app.get("/health")
def health():
    return {
        "status": "ok",
        "service": "skypdv-api",
        "timestamp": datetime.utcnow().isoformat(),
    }


@app.get("/user/profile")
def user_profile(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    terminal = getattr(current_user, "pdv_terminal", None)
    # pdv_terminal pode ser lista (relationship one-to-many). Pegamos o primeiro.
    if isinstance(terminal, list):
        terminal = terminal[0] if terminal else None
    total_products = 0
    if terminal:
        total_products = (
            db.query(PDVProduct)
            .filter(PDVProduct.terminal_id == terminal.id, PDVProduct.is_active == True)
            .count()
        )

    return {
        "context": "self",
        "is_authenticated": True,
        "is_me": True,
        "can_edit": True,
        "is_following": False,
        "is_follower": False,
        "user": {
            "id": current_user.id,
            "username": current_user.username,
            "email": current_user.email,
            "name": current_user.name,
            "phone": current_user.phone,
            "active": current_user.is_active,
            "profile_image": current_user.profile_image_url,
            "verification_status": "verified" if current_user.is_verified else "unverified",
        },
        "stats": {
            "total_products": total_products,
            "total_followers": 0,
            "total_following": 0,
        },
    }


@app.post("/user/phone")
def update_phone(
    phone: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    # Simples: atualizar telefone do usuário autenticado
    user = db.query(User).filter(User.id == current_user.id).first()
    if not user:
        return {"status": "error", "message": "User not found"}
    user.phone = phone
    db.add(user)
    db.commit()
    return {"status": "ok", "phone": phone}


app.include_router(categories_router)
app.include_router(payment_methods_router)
app.include_router(sky_pdv_router)
app.include_router(manager_router)
app.include_router(realtime_router)


@app.post("/manager/billing/skywallet/webhook")
async def skywallet_billing_webhook(
    request: Request,
    db: Session = Depends(get_db),
):
    """Confirmação SkyWallet (payment link). Sem JWT — validado por HMAC."""
    from controllers import billing as billing_controller

    raw = await request.body()
    signature = request.headers.get("X-Webhook-Signature")
    return billing_controller.handle_skywallet_webhook(db, raw, signature)

# Legacy accounts routes without /skypdv prefix (frontend fallback)
@app.get("/accounts", response_model=List[schemas.PDVAccount])
def list_accounts_root(
    status: Optional[str] = Query(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return controller.get_accounts(db, current_user.id, status)


@app.post("/accounts", response_model=schemas.PDVAccount)
def create_account_root(
    data: schemas.PDVAccountCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return controller.create_account(db, data, current_user.id)


@app.get("/accounts/{account_id}", response_model=schemas.PDVAccount)
def get_account_root(
    account_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return controller.get_account(db, account_id, current_user.id)


@app.put("/accounts/{account_id}", response_model=schemas.PDVAccount)
def update_account_root(
    account_id: int,
    data: schemas.PDVAccountUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return controller.update_account(db, account_id, data, current_user.id)


@app.post("/accounts/{account_id}/items", response_model=schemas.PDVAccount)
def add_items_root(
    account_id: int,
    items: List[schemas.PDVAccountItemCreate],
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return controller.add_items_to_account(db, account_id, items, current_user.id)


@app.post("/accounts/{account_id}/close", response_model=schemas.PDVAccount)
def close_account_root(
    account_id: int,
    data: schemas.PDVAccountClose,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return controller.close_account(db, account_id, data, current_user.id)


@app.delete("/accounts/{account_id}")
def delete_account_root(
    account_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return controller.delete_account(db, account_id, current_user.id)

# FastFood compatibility routes without /skypdv prefix (frontend legacy)
def _get_or_create_fastfood_restaurant(db: Session, current_user: User) -> FastFoodRestaurant:
    restaurant = db.query(FastFoodRestaurant).filter(FastFoodRestaurant.user_id == current_user.id).first()
    if restaurant:
        return restaurant

    terminal = controller.get_or_create_terminal(db, current_user.id, create_if_missing=True)
    fallback_name = terminal.name if terminal else (current_user.name or "Restaurante")

    restaurant = FastFoodRestaurant(
        user_id=current_user.id,
        name=fallback_name,
        category="restaurant",
        is_open=False,
        active=True,
        phone=terminal.phone if terminal else None,
        address=terminal.address if terminal else None,
    )
    db.add(restaurant)
    db.commit()
    db.refresh(restaurant)
    return restaurant


@app.post("/fastfood/restaurants")
async def create_fastfood_restaurant_root(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    data = await request.form()
    name = data.get("name") or "FastFood"
    restaurant = FastFoodRestaurant(
        user_id=current_user.id,
        name=name,
        category=data.get("category") or "restaurant",
        is_open=False,
        active=True,
        phone=data.get("phone"),
        address=data.get("address"),
    )
    db.add(restaurant)
    db.commit()
    db.refresh(restaurant)
    return restaurant


@app.get("/fastfood/restaurants/mine")
def list_my_restaurants_root(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = _get_or_create_fastfood_restaurant(db, current_user)
    return [restaurant]


@app.get("/fastfood/restaurants/{restaurant_id}/tables")
def list_tables(
    restaurant_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = db.query(FastFoodRestaurant).filter(
        FastFoodRestaurant.id == restaurant_id,
        FastFoodRestaurant.user_id == current_user.id,
    ).first()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurant not found")
    return (
        db.query(RestaurantTable)
        .filter(RestaurantTable.restaurant_id == restaurant.id)
        .order_by(RestaurantTable.id)
        .all()
    )


@app.post("/fastfood/restaurants/{restaurant_id}/tables", status_code=201)
def create_table(
    restaurant_id: int,
    table: schemas.RestaurantTableCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = db.query(FastFoodRestaurant).filter(
        FastFoodRestaurant.id == restaurant_id,
        FastFoodRestaurant.user_id == current_user.id,
    ).first()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurant not found")

    new_table = RestaurantTable(
        restaurant_id=restaurant.id,
        table_number=table.table_number,
        seats=table.seats,
        shape=table.shape,
        width=table.width,
        height=table.height,
        position_x=table.position_x,
        position_y=table.position_y,
        status=table.status or "available",
    )
    db.add(new_table)
    db.commit()
    db.refresh(new_table)
    return new_table


@app.put("/fastfood/restaurants/{restaurant_id}/tables/{table_id}")
def update_table(
    restaurant_id: int,
    table_id: int,
    data: schemas.RestaurantTableUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = db.query(FastFoodRestaurant).filter(
        FastFoodRestaurant.id == restaurant_id,
        FastFoodRestaurant.user_id == current_user.id,
    ).first()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurant not found")

    table = (
        db.query(RestaurantTable)
        .filter(RestaurantTable.restaurant_id == restaurant.id, RestaurantTable.id == table_id)
        .first()
    )
    if not table:
        raise HTTPException(status_code=404, detail="Table not found")

    for field, value in data.model_dump(exclude_unset=True).items():
        setattr(table, field, value)
    db.add(table)
    db.commit()
    db.refresh(table)
    return table


@app.patch("/fastfood/restaurants/{restaurant_id}/tables/{table_id}/position")
def update_table_position(
    restaurant_id: int,
    table_id: int,
    data: schemas.RestaurantTablePosition,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = db.query(FastFoodRestaurant).filter(
        FastFoodRestaurant.id == restaurant_id,
        FastFoodRestaurant.user_id == current_user.id,
    ).first()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurant not found")

    table = (
        db.query(RestaurantTable)
        .filter(RestaurantTable.restaurant_id == restaurant.id, RestaurantTable.id == table_id)
        .first()
    )
    if not table:
        raise HTTPException(status_code=404, detail="Table not found")

    table.position_x = data.position_x
    table.position_y = data.position_y
    db.add(table)
    db.commit()
    db.refresh(table)
    return table


@app.delete("/fastfood/restaurants/{restaurant_id}/tables/{table_id}")
def delete_table(
    restaurant_id: int,
    table_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    restaurant = db.query(FastFoodRestaurant).filter(
        FastFoodRestaurant.id == restaurant_id,
        FastFoodRestaurant.user_id == current_user.id,
    ).first()
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurant not found")

    table = (
        db.query(RestaurantTable)
        .filter(RestaurantTable.restaurant_id == restaurant.id, RestaurantTable.id == table_id)
        .first()
    )
    if not table:
        raise HTTPException(status_code=404, detail="Table not found")

    db.delete(table)
    db.commit()
    return {"message": "Table deleted"}
