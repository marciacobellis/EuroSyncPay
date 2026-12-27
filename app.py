"""EuroSync Pay: progetto didattico. Account reali, denaro simulato."""
import os, secrets
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from flask import Flask, render_template, request, session, redirect, url_for, flash, abort
from sqlalchemy import create_engine, MetaData, Table, Column, Integer, String, select, insert, update
from sqlalchemy.exc import IntegrityError
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.middleware.proxy_fix import ProxyFix
import segno

online = bool(os.environ.get("VERCEL"))
url = os.environ.get("DATABASE_URL", "sqlite:///eurosync.db")
if online and url.startswith("sqlite"):
    raise RuntimeError("Collega un database Postgres (DATABASE_URL)")
for prefisso in ("postgres://", "postgresql://"):
    if url.startswith(prefisso):
        url = "postgresql+psycopg://" + url[len(prefisso):]

app = Flask(__name__, static_folder="public", static_url_path="")
app.secret_key = os.environ["SECRET_KEY"] if online else "solo-locale"
app.config.update(SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_SECURE=online)
app.wsgi_app = ProxyFix(app.wsgi_app)

db = create_engine(url, pool_pre_ping=True)
meta = MetaData()
U = Table("utenti", meta, Column("id", Integer, primary_key=True), Column("email", String(120), unique=True),
          Column("password", String(300)), Column("ruolo", String(10)), Column("nome", String(60)),
          Column("wallet", Integer, default=0))
P = Table("parcelle", meta, Column("id", Integer, primary_key=True), Column("azienda", Integer),
          Column("cliente", String(120)), Column("descr", String(80)), Column("totale", Integer),
          Column("digitale", Integer), Column("sepa", Integer), Column("sconto", Integer, default=0),
          Column("stato", String(20), default="da pagare"))
PI = Table("piva", meta, Column("utente", Integer, primary_key=True), Column("numero", String(11)))
meta.create_all(db)


def centesimi(t):
    try:
        v = Decimal(t.strip().replace(",", "."))
        if v.is_finite() and 0 < v <= 1_000_000:
            return int((v * 100).quantize(Decimal(1), ROUND_HALF_UP))
    except InvalidOperation:
        pass
    return 0


def bonus(c):
    return int(Decimal(c).scaleb(-2).quantize(Decimal(1), ROUND_HALF_UP))


@app.template_filter("euro")
def euro(c):
    return f"{c / 100:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".") + " €"


def utente():
    if "uid" not in session:
        return None
    with db.connect() as c:
        return c.execute(select(U).where(U.c.id == session["uid"])).first()


@app.before_request
def proteggi():
    session.setdefault("csrf", secrets.token_hex(16))
    if request.method == "POST" and request.form.get("csrf") != session["csrf"]:
        abort(400)


def torna(p=""):
    return redirect(url_for("home", p=p))


@app.get("/")
def home():
    u = utente()
    pagina = request.args.get("p", "")
    righe, clienti, qr = [], [], {}
    scelta = request.args.get("id", type=int)
    if u:
        filtro = P.c.azienda == u.id if u.ruolo == "azienda" else P.c.cliente == u.email
        with db.connect() as c:
            righe = c.execute(select(P).where(filtro).order_by(P.c.id.desc())).all()
        valide = ["dashboard", "nuova", "registro", "clienti", "wallet"] if u.ruolo == "azienda" else ["registro", "wallet"]
        if pagina not in valide:
            pagina = valide[1] if u.ruolo == "azienda" else "registro"
        clienti = sorted({r.cliente for r in righe})
        for r in righe:
            if r.stato == "da pagare":
                link = url_for("apri", pid=r.id, c=secrets.token_hex(4), _external=True)
                qr[r.id] = segno.make(link).svg_data_uri(scale=4)
    ultima = next((r for r in righe if r.id == scelta), righe[0] if righe else None)
    incassato = sum((r.digitale if r.stato != "da pagare" else 0) + (r.sepa if r.stato == "pagata" else 0) for r in righe)
    if not u:
        return render_template("login.html", scheda=request.args.get("scheda", "accedi"),
                               tipo=request.args.get("tipo", "cittadino"))
    return render_template("index.html", u=u, pagina=pagina, righe=righe, ultima=ultima, qr=qr,
                           clienti=clienti, incassato=incassato,
                           attesa=sum(r.totale - r.sconto for r in righe) - incassato)


@app.get("/apri/<int:pid>")
def apri(pid):
    """Link contenuto nel QR."""
    return redirect(url_for("home", p="registro", id=pid))


@app.post("/registrati")
def registrati():
    f = request.form
    email, pw, nome = f.get("email", "").strip().lower()[:120], f.get("password", ""), f.get("nome", "").strip()[:60]
    ruolo = "azienda" if f.get("ruolo") == "azienda" else "cittadino"
    piva = f.get("piva", "").strip()
    riprova = url_for("home", scheda="crea", tipo=ruolo)
    if "@" not in email or len(pw) < 8 or not nome:
        flash("Compila tutto: la password deve avere almeno 8 caratteri.")
        return redirect(riprova)
    if ruolo == "azienda" and not (len(piva) == 11 and piva.isdigit()):
        flash("La Partita IVA deve avere 11 cifre.")
        return redirect(riprova)
    try:
        with db.begin() as c:
            uid = c.execute(insert(U).values(email=email, password=generate_password_hash(pw, method="pbkdf2"),
                                             ruolo=ruolo, nome=nome, wallet=0)).inserted_primary_key[0]
            if ruolo == "azienda":
                c.execute(insert(PI).values(utente=uid, numero=piva))
    except IntegrityError:
        flash("Indirizzo già registrato: usa Accedi.")
        return redirect(url_for("home", tipo=ruolo))
    session["uid"] = uid
    return torna()


@app.post("/accedi")
def accedi():
    f = request.form
    with db.connect() as c:
        u = c.execute(select(U).where(U.c.email == f.get("email", "").strip().lower())).first()
    if u and u.ruolo == f.get("ruolo") and check_password_hash(u.password, f.get("password", "")):
        session["uid"] = u.id
        return redirect(request.referrer or url_for("home"))
    flash("Dati errati. Controlla email, password e tipo di account.")
    return redirect(url_for("home", tipo=f.get("ruolo")))


@app.post("/esci")
def esci():
    session.clear()
    return torna()


@app.post("/parcella")
def parcella():
    u, f = utente(), request.form
    tot = centesimi(f.get("importo", ""))
    cliente, descr = f.get("cliente", "").strip().lower()[:120], f.get("descrizione", "").strip()[:80]
    if not u or u.ruolo != "azienda" or not tot or "@" not in cliente or not descr:
        flash("Controlla email del cliente, descrizione e importo.")
        return torna("nuova")
    with db.begin() as c:
        c.execute(insert(P).values(azienda=u.id, cliente=cliente, descr=descr, totale=tot, sconto=0,
                                   digitale=min(tot, 300000), sepa=max(tot - 300000, 0), stato="da pagare"))
    flash("Parcella creata: il cliente può inquadrare il QR.")
    return torna("nuova")


def accredita(c, importo, *condizioni):
    for cond in condizioni:
        c.execute(update(U).where(cond).values(wallet=U.c.wallet + bonus(importo)))


@app.post("/paga/<int:pid>")
def paga(pid):
    u = utente()
    if not u or u.ruolo != "cittadino":
        abort(403)
    if request.form.get("carta", "").replace(" ", "") != "4242424242424242":
        flash("Demo: usa solo la carta di prova 4242 4242 4242 4242. Mai una carta vera.")
        return torna("registro")
    with db.begin() as c:
        r = c.execute(select(P).where(P.c.id == pid, P.c.cliente == u.email)).first()
        if not r:
            abort(404)
        saldo = c.execute(select(U.c.wallet).where(U.c.id == u.id)).scalar()
        sconto = min(saldo, r.totale) if request.form.get("usa_wallet") else 0
        dovuto = r.totale - sconto
        dig, sepa = min(dovuto, 300000), max(dovuto - 300000, 0)
        fatto = c.execute(update(P).where(P.c.id == pid, P.c.stato == "da pagare").values(
            sconto=sconto, digitale=dig, sepa=sepa, stato="attesa bonifico" if sepa else "pagata")).rowcount
        if fatto:
            preso = c.execute(update(U).where(U.c.id == u.id, U.c.wallet >= sconto).values(wallet=U.c.wallet - sconto)).rowcount
            if not preso:
                abort(409)
            accredita(c, dig, U.c.id == u.id, U.c.id == r.azienda)
            session["festa"] = True
            flash(f"Pagamento riuscito! Bonus: {euro(bonus(dig))}")
    return torna("registro")


@app.post("/bonifico/<int:pid>")
def bonifico(pid):
    u = utente()
    if not u or u.ruolo != "azienda":
        abort(403)
    with db.begin() as c:
        mia = (P.c.id == pid) & (P.c.azienda == u.id)
        r = c.execute(select(P).where(mia)).first()
        if r and c.execute(update(P).where(mia, P.c.stato == "attesa bonifico").values(stato="pagata")).rowcount:
            accredita(c, r.sepa, U.c.id == u.id, U.c.email == r.cliente)
            flash("Bonifico confermato.")
    return torna("registro")


@app.post("/reinvesti")
def reinvesti():
    u, v = utente(), centesimi(request.form.get("importo", ""))
    ok = 0
    if u and v:
        with db.begin() as c:
            ok = c.execute(update(U).where(U.c.id == u.id, U.c.wallet >= v).values(wallet=U.c.wallet - v)).rowcount
    flash(f"Hai reinvestito {euro(v)}." if ok else "Importo non valido o saldo insufficiente.")
    return torna("wallet")


if __name__ == "__main__":
    app.run(debug=True)
