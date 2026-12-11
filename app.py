import io
import os
import uuid
from datetime import datetime, timedelta, timezone

import qrcode
from bson.errors import InvalidId
from bson.objectid import ObjectId
from flask import (
    Flask,
    abort,
    flash,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from pymongo import MongoClient, ReturnDocument
from pymongo.errors import PyMongoError
from werkzeug.security import check_password_hash, generate_password_hash

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "clave_secreta_refaccionaria_ice_2026")

# Conexión a MongoDB Atlas con soporte UTC (tz_aware=True)
mongo_uri = os.environ.get("MONGO_URI")
if not mongo_uri:
    if os.environ.get("RENDER"):
        raise RuntimeError("Configura la variable de entorno MONGO_URI en Render.")
    # Pega aquí tu URI de MongoDB Atlas para pruebas locales si no usas archivo .env
    mongo_uri = "mongodb+srv://gekkos:22042506102008@buffalos.ybktt6y.mongodb.net/"

cliente = MongoClient(
    mongo_uri,
    serverSelectionTimeoutMS=10000,
    tz_aware=True,
)

base_datos = cliente["refaccionaria_ice"]
piezas = base_datos["piezas"]
usuarios = base_datos["usuarios"]
pedidos = base_datos["pedidos"]
reservas = base_datos["reservas"]

DURACION_RESERVA_MINUTOS = 5

# Crear índices recomendados en Atlas
try:
    reservas.create_index([("reserva_id", 1), ("producto_id", 1)], unique=True)
    reservas.create_index("vence_en")
except Exception:
    pass

# Inicializar campos de disponibilidad en productos existentes (si aún no los tienen)
try:
    piezas.update_many(
        {"existencias": {"$exists": False}},
        {"$set": {"existencias": 10, "reservadas": 0}},
    )
except Exception:
    pass


def es_admin():
    return session.get("rol") == "admin"


def ahora_utc():
    return datetime.now(timezone.utc)


def obtener_reserva_id():
    if not session.get("reserva_id"):
        session["reserva_id"] = uuid.uuid4().hex
    return session["reserva_id"]


def url_base_publica():
    base_configurada = os.environ.get("APP_BASE_URL", "").strip().rstrip("/")
    if base_configurada:
        return base_configurada
    return request.url_root.rstrip("/")


def enlace_ficha_publica(producto_id, con_escaneo=True):
    ruta = url_for("ficha_publica", id=producto_id, escaneo=1 if con_escaneo else None)
    return f"{url_base_publica()}{ruta}"


def enlace_qr_producto(producto_id):
    return url_for("qr_producto", id=producto_id)


def liberar_reservas_vencidas():
    """Busca reservas activas cuyo tiempo haya expirado y devuelve el stock una sola vez."""
    try:
        vencidas = list(
            reservas.find({
                "estado": "activa",
                "vence_en": {"$lte": ahora_utc()},
            })
        )
        for candidata in vencidas:
            try:
                with cliente.start_session() as mongo_session:
                    with mongo_session.start_transaction():
                        eliminada = reservas.find_one_and_delete(
                            {"_id": candidata["_id"], "estado": "activa"},
                            session=mongo_session,
                        )
                        if eliminada:
                            piezas.update_one(
                                {"_id": eliminada["producto_id"]},
                                {"$inc": {"reservadas": -int(eliminada["cantidad"])}},
                                session=mongo_session,
                            )
            except PyMongoError:
                # Respaldo si el entorno local no soporta transacciones
                eliminada = reservas.find_one_and_delete(
                    {"_id": candidata["_id"], "estado": "activa"}
                )
                if eliminada:
                    piezas.update_one(
                        {"_id": eliminada["producto_id"]},
                        {"$inc": {"reservadas": -int(eliminada["cantidad"])}},
                    )
    except Exception:
        pass


def reservar_unidad(producto_id, reserva_id):
    """Aparta 1 unidad de forma atómica solo si (existencias - reservadas) > 0."""
    ahora = ahora_utc()
    vence = ahora + timedelta(minutes=DURACION_RESERVA_MINUTOS)
    try:
        oid = ObjectId(producto_id)
    except InvalidId:
        return False

    filtro_disponibilidad = {
        "_id": oid,
        "estado": "Disponible",
        "$expr": {
            "$gt": [
                {
                    "$subtract": [
                        {"$ifNull": ["$existencias", 0]},
                        {"$ifNull": ["$reservadas", 0]},
                    ]
                },
                0,
            ]
        },
    }

    try:
        with cliente.start_session() as mongo_session:
            with mongo_session.start_transaction():
                producto = piezas.find_one_and_update(
                    filtro_disponibilidad,
                    {"$inc": {"reservadas": 1}},
                    return_document=ReturnDocument.AFTER,
                    session=mongo_session,
                )
                if producto is None:
                    return False

                reservas.update_one(
                    {"reserva_id": reserva_id, "producto_id": oid},
                    {
                        "$inc": {"cantidad": 1},
                        "$set": {"estado": "activa", "vence_en": vence},
                        "$setOnInsert": {"creada_en": ahora},
                    },
                    upsert=True,
                    session=mongo_session,
                )
        return True
    except PyMongoError:
        # Ejecución atómica sin sesión multi-documento (fallback)
        producto = piezas.find_one_and_update(
            filtro_disponibilidad,
            {"$inc": {"reservadas": 1}},
            return_document=ReturnDocument.AFTER,
        )
        if producto is None:
            return False

        reservas.update_one(
            {"reserva_id": reserva_id, "producto_id": oid},
            {
                "$inc": {"cantidad": 1},
                "$set": {"estado": "activa", "vence_en": vence},
                "$setOnInsert": {"creada_en": ahora},
            },
            upsert=True,
        )
        return True


@app.context_processor
def datos_carrito():
    """Calcula la insignia del carrito leyendo directamente las reservas activas en Atlas."""
    reserva_id = session.get("reserva_id")
    if not reserva_id:
        return {"cantidad_carrito": 0}
    try:
        items = reservas.find({
            "reserva_id": reserva_id,
            "estado": "activa",
            "vence_en": {"$gt": ahora_utc()},
        })
        cantidad = sum(int(item["cantidad"]) for item in items)
        return {"cantidad_carrito": cantidad}
    except Exception:
        return {"cantidad_carrito": 0}


# --- AUTENTICACIÓN ---
@app.route("/registro", methods=["GET", "POST"])
def registro():
    if request.method == "POST":
        nombre_usuario = request.form.get("usuario", "").strip()
        contrasena = request.form.get("password", "").strip()
        rol = (
            "admin"
            if usuarios.count_documents({}) == 0 or request.form.get("es_admin")
            else "cliente"
        )

        if not nombre_usuario or not contrasena:
            return render_template("registro.html", error="Completa todos los campos.")

        if usuarios.find_one({"usuario": nombre_usuario}):
            return render_template("registro.html", error="El nombre de usuario ya existe.")

        hash_password = generate_password_hash(contrasena)
        usuarios.insert_one(
            {"usuario": nombre_usuario, "password": hash_password, "rol": rol}
        )
        flash("Cuenta creada correctamente. Ahora puedes iniciar sesión.", "success")
        return redirect(url_for("login"))

    return render_template("registro.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        nombre_usuario = request.form.get("usuario", "").strip()
        contrasena = request.form.get("password", "").strip()

        user = usuarios.find_one({"usuario": nombre_usuario})
        if user and check_password_hash(user["password"], contrasena):
            session["usuario"] = user["usuario"]
            session["rol"] = user.get("rol", "cliente")
            return redirect(url_for("catalogo"))

        return render_template("login.html", error="Usuario o contraseña incorrectos.")

    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("catalogo"))


# --- CATÁLOGO, DETALLE Y FICHA PÚBLICA QR ---
@app.route("/")
@app.route("/catalogo")
def catalogo():
    liberar_reservas_vencidas()
    busqueda = request.args.get("q", "").strip()
    categoria_filtro = request.args.get("categoria", "").strip()
    orden = request.args.get("orden", "nombre_asc")

    query = {}
    if busqueda:
        query["$or"] = [
            {"nombre": {"$regex": busqueda, "$options": "i"}},
            {"marca": {"$regex": busqueda, "$options": "i"}},
            {"modelo": {"$regex": busqueda, "$options": "i"}},
            {"categoria": {"$regex": busqueda, "$options": "i"}},
        ]
    if categoria_filtro:
        query["categoria"] = categoria_filtro

    sort_option = [("nombre", 1)]
    if orden == "precio_asc":
        sort_option = [("precio", 1)]
    elif orden == "precio_desc":
        sort_option = [("precio", -1)]

    lista_piezas = list(piezas.find(query).sort(sort_option))

    for producto in lista_piezas:
        pid = str(producto["_id"])
        producto["disponibles"] = max(
            0,
            int(producto.get("existencias", 0)) - int(producto.get("reservadas", 0)),
        )
        producto["enlace_ficha"] = enlace_ficha_publica(pid, con_escaneo=False)
        producto["enlace_qr"] = enlace_qr_producto(pid)

    categorias_disponibles = piezas.distinct("categoria")

    return render_template(
        "catalogo.html",
        piezas=lista_piezas,
        busqueda=busqueda,
        categoria_filtro=categoria_filtro,
        categorias=categorias_disponibles,
        orden=orden,
    )


@app.route("/producto/<id>")
def detalle_producto(id):
    liberar_reservas_vencidas()
    try:
        oid = ObjectId(id)
    except InvalidId:
        abort(404)
    pieza = piezas.find_one({"_id": oid})
    if not pieza:
        abort(404)
    pid = str(pieza["_id"])
    pieza["disponibles"] = max(
        0,
        int(pieza.get("existencias", 0)) - int(pieza.get("reservadas", 0)),
    )
    pieza["enlace_ficha"] = enlace_ficha_publica(pid, con_escaneo=False)
    pieza["enlace_qr"] = enlace_qr_producto(pid)
    return render_template("detalle.html", pieza=pieza)


@app.route("/ficha/<id>")
def ficha_publica(id):
    liberar_reservas_vencidas()
    try:
        oid = ObjectId(id)
    except InvalidId:
        abort(404)

    pieza_actual = piezas.find_one({"_id": oid})
    if not pieza_actual:
        abort(404)

    cambio_por_qr = False
    if request.args.get("escaneo") == "1":
        pieza = piezas.find_one_and_update(
            {"_id": oid},
            {
                "$set": {
                    "estado": "Vendido",
                    "existencias": 0,
                    "reservadas": 0,
                    "vendido_en": ahora_utc(),
                }
            },
            return_document=ReturnDocument.AFTER,
        )
        cambio_por_qr = True
    else:
        pieza = pieza_actual

    pid = str(pieza["_id"])
    pieza["id"] = pid
    pieza["disponibles"] = max(
        0,
        int(pieza.get("existencias", 0)) - int(pieza.get("reservadas", 0)),
    )
    pieza["enlace_ficha"] = enlace_ficha_publica(pid, con_escaneo=False)
    pieza["enlace_qr"] = enlace_qr_producto(pid)
    pieza["cambio_por_qr"] = cambio_por_qr

    return render_template("ficha_publica.html", pieza=pieza)


@app.route("/qr/producto/<id>")
def qr_producto(id):
    try:
        oid = ObjectId(id)
    except InvalidId:
        abort(404)
    if not piezas.find_one({"_id": oid}, {"_id": 1}):
        abort(404)

    destino = enlace_ficha_publica(str(oid), con_escaneo=True)
    img = qrcode.make(destino)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return send_file(buf, mimetype="image/png")


# --- CARRITO Y RESERVAS TEMPORALES ---
@app.route("/carrito")
def ver_carrito():
    liberar_reservas_vencidas()
    reserva_id = session.get("reserva_id")
    productos_carrito = []
    total = 0

    items = (
        list(
            reservas.find({
                "reserva_id": reserva_id,
                "estado": "activa",
                "vence_en": {"$gt": ahora_utc()},
            })
        )
        if reserva_id
        else []
    )

    for item in items:
        producto = piezas.find_one({"_id": item["producto_id"]})
        if not producto:
            continue
        cantidad = int(item["cantidad"])
        precio = float(producto.get("precio", 0))
        subtotal = round(precio * cantidad, 2)
        productos_carrito.append({
            "id": str(producto["_id"]),
            "nombre": producto.get("nombre", "Producto"),
            "marca": producto.get("marca", "ICE"),
            "precio": precio,
            "cantidad": cantidad,
            "subtotal": subtotal,
            "imagen": producto.get("imagen", ""),
        })
        total += subtotal

    vence_en = min((i["vence_en"] for i in items), default=None)

    return render_template(
        "carrito.html",
        carrito=productos_carrito,
        total=round(total, 2),
        vence_en=vence_en,
    )


@app.route("/carrito/agregar/<producto_id>", methods=["POST"])
def agregar_al_carrito(producto_id):
    if not ObjectId.is_valid(producto_id):
        abort(404)
    liberar_reservas_vencidas()
    reserva_id = obtener_reserva_id()

    if reservar_unidad(producto_id, reserva_id):
        flash("Producto reservado durante 5 minutos.", "success")
    else:
        flash("La última unidad acaba de ser reservada por otro cliente.", "warning")

    return redirect(request.referrer or url_for("catalogo"))


@app.route("/carrito/eliminar/<producto_id>", methods=["POST"])
def eliminar_del_carrito(producto_id):
    if not ObjectId.is_valid(producto_id):
        abort(404)
    reserva_id = session.get("reserva_id")
    oid = ObjectId(producto_id)

    if reserva_id:
        try:
            with cliente.start_session() as mongo_session:
                with mongo_session.start_transaction():
                    eliminada = reservas.find_one_and_delete(
                        {
                            "reserva_id": reserva_id,
                            "producto_id": oid,
                            "estado": "activa",
                        },
                        session=mongo_session,
                    )
                    if eliminada:
                        piezas.update_one(
                            {"_id": oid},
                            {"$inc": {"reservadas": -int(eliminada["cantidad"])}},
                            session=mongo_session,
                        )
        except PyMongoError:
            eliminada = reservas.find_one_and_delete(
                {
                    "reserva_id": reserva_id,
                    "producto_id": oid,
                    "estado": "activa",
                }
            )
            if eliminada:
                piezas.update_one(
                    {"_id": oid},
                    {"$inc": {"reservadas": -int(eliminada["cantidad"])}},
                )

    flash("Reserva cancelada y producto liberado al inventario.", "success")
    return redirect(url_for("ver_carrito"))


@app.route("/checkout", methods=["GET", "POST"])
def checkout():
    liberar_reservas_vencidas()
    reserva_id = session.get("reserva_id")
    items = (
        list(
            reservas.find({
                "reserva_id": reserva_id,
                "estado": "activa",
                "vence_en": {"$gt": ahora_utc()},
            })
        )
        if reserva_id
        else []
    )

    if not items:
        flash("Tu reserva ha expirado o el carrito está vacío.", "warning")
        return redirect(url_for("catalogo"))

    carrito_items = []
    total = 0
    for item in items:
        prod = piezas.find_one({"_id": item["producto_id"]})
        if prod:
            sub = round(float(prod.get("precio", 0)) * int(item["cantidad"]), 2)
            carrito_items.append({
                "id": str(prod["_id"]),
                "nombre": prod["nombre"],
                "precio": float(prod.get("precio", 0)),
                "cantidad": int(item["cantidad"]),
                "subtotal": sub,
            })
            total += sub

    if request.method == "POST":
        items_vigentes = list(
            reservas.find({
                "reserva_id": reserva_id,
                "estado": "activa",
                "vence_en": {"$gt": ahora_utc()},
            })
        )
        if not items_vigentes:
            flash("El tiempo de reserva terminó antes de confirmar.", "warning")
            return redirect(url_for("catalogo"))

        pedido = {
            "usuario": session.get("usuario", "Invitado"),
            "reserva_id": reserva_id,
            "items": carrito_items,
            "total": round(total, 2),
            "metodo_pago": request.form.get("metodo_pago"),
            "metodo_envio": request.form.get("metodo_envio"),
            "direccion": request.form.get("direccion"),
            "fecha": ahora_utc(),
        }

        try:
            with cliente.start_session() as mongo_session:
                with mongo_session.start_transaction():
                    for item in items_vigentes:
                        cant = int(item["cantidad"])
                        piezas.update_one(
                            {"_id": item["producto_id"]},
                            {"$inc": {"existencias": -cant, "reservadas": -cant}},
                            session=mongo_session,
                        )
                        reservas.delete_one({"_id": item["_id"]}, session=mongo_session)
                    pedidos.insert_one(pedido, session=mongo_session)
        except PyMongoError:
            for item in items_vigentes:
                cant = int(item["cantidad"])
                piezas.update_one(
                    {"_id": item["producto_id"]},
                    {"$inc": {"existencias": -cant, "reservadas": -cant}},
                )
                reservas.delete_one({"_id": item["_id"]})
            pedidos.insert_one(pedido)

        session.pop("reserva_id", None)
        return render_template("confirmacion.html", pedido=pedido)

    return render_template("checkout.html", carrito=carrito_items, total=round(total, 2))


# --- PANEL DE ADMINISTRADOR ---
@app.route("/admin/inventario")
def admin_inventario():
    if not es_admin():
        abort(403)
    liberar_reservas_vencidas()
    lista = list(piezas.find().sort("nombre", 1))
    for item in lista:
        pid = str(item["_id"])
        item["enlace_ficha"] = enlace_ficha_publica(pid, con_escaneo=False)
        item["enlace_qr"] = enlace_qr_producto(pid)
    return render_template("admin_inventario.html", piezas=lista)


@app.route("/admin/agregar", methods=["GET", "POST"])
def admin_agregar():
    if not es_admin():
        abort(403)
    if request.method == "POST":
        nueva_pieza = {
            "nombre": request.form.get("nombre", "").strip(),
            "marca": request.form.get("marca", "").strip(),
            "modelo": request.form.get("modelo", "").strip(),
            "anio": request.form.get("anio", "").strip(),
            "categoria": request.form.get("categoria", "").strip(),
            "precio": float(request.form.get("precio", 0)),
            "existencias": int(request.form.get("existencias", 10)),
            "reservadas": 0,
            "estado": request.form.get("estado", "Disponible"),
            "imagen": request.form.get("imagen", "").strip()
            or "https://via.placeholder.com/300x200?text=Refaccion",
            "descripcion": request.form.get("descripcion", "").strip(),
        }
        piezas.insert_one(nueva_pieza)
        flash("Refacción agregada al inventario.", "success")
        return redirect(url_for("admin_inventario"))
    return render_template("admin_agregar.html")


@app.route("/admin/editar/<id>", methods=["GET", "POST"])
def admin_editar(id):
    if not es_admin():
        abort(403)
    try:
        oid = ObjectId(id)
    except InvalidId:
        abort(404)
    pieza = piezas.find_one({"_id": oid})
    if not pieza:
        abort(404)

    if request.method == "POST":
        piezas.update_one(
            {"_id": oid},
            {
                "$set": {
                    "nombre": request.form.get("nombre", "").strip(),
                    "marca": request.form.get("marca", "").strip(),
                    "modelo": request.form.get("modelo", "").strip(),
                    "anio": request.form.get("anio", "").strip(),
                    "categoria": request.form.get("categoria", "").strip(),
                    "precio": float(request.form.get("precio", 0)),
                    "existencias": int(
                        request.form.get("existencias", pieza.get("existencias", 10))
                    ),
                    "estado": request.form.get("estado", "Disponible"),
                    "imagen": request.form.get("imagen", "").strip(),
                    "descripcion": request.form.get("descripcion", "").strip(),
                }
            },
        )
        flash("Producto actualizado.", "success")
        return redirect(url_for("admin_inventario"))
    return render_template("admin_editar.html", pieza=pieza)


@app.route("/admin/eliminar/<id>", methods=["POST"])
def admin_eliminar(id):
    if not es_admin():
        abort(403)
    try:
        oid = ObjectId(id)
    except InvalidId:
        abort(404)
    piezas.delete_one({"_id": oid})
    flash("Producto eliminado.", "success")
    return redirect(url_for("admin_inventario"))


@app.route("/ayuda")
def ayuda():
    fecha = datetime.now().strftime("%d/%m/%Y %H:%M")
    return render_template("ayuda.html", fecha=fecha)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False)