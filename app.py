"""EuroSync Pay: demo didattica. Tutti i pagamenti e gli accessi sono simulati."""
import os
import secrets
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from flask import Flask, render_template, request, session, redirect, url_for, flash
import segno

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "solo-per-demo")

BONUS = Decimal("0.01")      # percentuale bonus: 1%
LIMITE = 300000              # quota massima in euro digitale (centesimi)
ACCESSI = {"azienda": ["PEC"], "cittadino": ["SPID", "CIE", "Carta d'identità"]}


def centesimi(testo):
    try:
        v = Decimal(testo.strip().replace(",", "."))
        if not v.is_finite() or not 0 < v <= 1_000_000:
            return None
        return int((v * 100).quantize(Decimal(1), ROUND_HALF_UP)) or None
    except InvalidOperation:
        return None


def bonus(c):
    return int((c * BONUS).quantize(Decimal(1), ROUND_HALF_UP))


@app.template_filter("euro")
def euro(c):
    return f"{c / 100:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".") + " €"


def stato():
    session.setdefault("parcelle", [])
    session.setdefault("wallet", {"azienda": 0, "cittadino": 0})
    session.setdefault("numero", 0)
    session.setdefault("clienti", ["Azienda ABC S.r.l.", "Mario Bianchi"])
    session.setdefault("studio", "Marco Rossi")
    return session


def accredita(incassato):
    for ruolo in ("azienda", "cittadino"):
        session["wallet"][ruolo] += bonus(incassato)


MENU = {
    "azienda": [("dashboard", "📊", "Dashboard"), ("nuova", "📄", "Nuova Parcella"),
                ("registro", "🗂️", "Registro Incassi"), ("clienti", "👥", "Clienti"),
                ("wallet", "👛", "My Wallet"), ("config", "⚙️", "Configurazione")],
    "cittadino": [("registro", "📄", "Le mie parcelle"), ("wallet", "👛", "My Wallet")],
}


@app.get("/")
def home():
    s = stato()
    ruolo = s.get("ruolo")
    pagina = request.args.get("p", "")
    voci = MENU.get(ruolo, [])
    if voci and pagina not in [v[0] for v in voci]:
        pagina = "nuova" if ruolo == "azienda" else "registro"
    parcelle = s["parcelle"][::-1]
    qr = {}
    for p in parcelle:          # un codice nuovo ogni volta che la pagina si apre
        if p["stato"] == "da pagare":
            codice = secrets.token_hex(4).upper()
            testo = f"DEMO|EuroSync|{p['id']}|{p['digitale']/100:.2f}|{codice}"
            qr[p["id"]] = (segno.make(testo, error="m").svg_data_uri(scale=5), codice)
    incassato = sum(p["digitale"] + (p["sepa"] if p["stato"] == "pagata" else 0)
                    for p in parcelle if p["stato"] != "da pagare")
    attesa = sum(p["totale"] - p["sconto"] for p in parcelle) - incassato
    return render_template("index.html", ruolo=ruolo, accessi=ACCESSI, voci=voci, pagina=pagina,
                           parcelle=parcelle, ultima=parcelle[0] if parcelle else None, qr=qr,
                           wallet=s["wallet"], clienti=s["clienti"], studio=s["studio"],
                           incassato=incassato, attesa=attesa)


@app.post("/cliente")
def cliente():
    s = stato()
    nome = request.form.get("nome", "").strip()[:40]
    if s.get("ruolo") == "azienda" and nome and nome not in s["clienti"]:
        s["clienti"] = (s["clienti"] + [nome])[-8:]
        flash("Cliente aggiunto.")
    return redirect(url_for("home", p="clienti"))


@app.post("/config")
def config():
    s = stato()
    nome = request.form.get("studio", "").strip()[:30]
    if s.get("ruolo") == "azienda" and nome:
        s["studio"] = nome
        flash("Nome dello studio salvato.")
    return redirect(url_for("home", p="config"))


@app.post("/accedi/<ruolo>")
def accedi(ruolo):
    metodo = request.form.get("metodo")
    if metodo in ACCESSI.get(ruolo, []):
        stato()["ruolo"] = ruolo
        flash(f"Accesso simulato con {metodo}.")
    return redirect(url_for("home"))


@app.post("/esci")
def esci():
    session.pop("ruolo", None)
    return redirect(url_for("home"))


@app.post("/parcella")
def nuova():
    s = stato()
    totale = centesimi(request.form.get("importo", ""))
    cliente = request.form.get("cliente", "").strip()[:40]
    descr = request.form.get("descrizione", "").strip()[:60]
    if s.get("ruolo") != "azienda" or not (totale and cliente and descr):
        flash("Controlla i campi: l'importo deve essere tra 0,01 e 1.000.000 €.")
        return redirect(url_for("home"))
    s["numero"] += 1
    p = dict(id=s["numero"], cliente=cliente, descr=descr, totale=totale, sconto=0,
             digitale=min(totale, LIMITE), sepa=max(totale - LIMITE, 0), stato="da pagare")
    s["parcelle"] = (s["parcelle"] + [p])[-8:]   # il cookie ha poco spazio
    flash(f"Parcella n. {p['id']} creata. Esci ed entra come cittadino per pagarla.")
    return redirect(url_for("home"))


@app.post("/paga/<int:pid>")
def paga(pid):
    s = stato()
    p = next((x for x in s["parcelle"] if x["id"] == pid), None)
    if not s.get("ruolo") or not p:
        return redirect(url_for("home", p=request.form.get("torna", "")))
    if p["stato"] == "da pagare":
        if request.form.get("usa_wallet") and s["ruolo"] == "cittadino":
            p["sconto"] = min(s["wallet"]["cittadino"], p["totale"])
            s["wallet"]["cittadino"] -= p["sconto"]
        dovuto = p["totale"] - p["sconto"]
        p["digitale"], p["sepa"] = min(dovuto, LIMITE), max(dovuto - LIMITE, 0)
        accredita(p["digitale"])
        p["stato"] = "attesa bonifico" if p["sepa"] else "pagata"
        flash(f"Pagati {euro(p['digitale'])}. Bonus nel My Wallet: {euro(bonus(p['digitale']))}.")
    elif p["stato"] == "attesa bonifico":
        accredita(p["sepa"])
        p["stato"] = "pagata"
        flash(f"Bonifico registrato. Bonus nel My Wallet: {euro(bonus(p['sepa']))}.")
    s.modified = True
    return redirect(url_for("home", p=request.form.get("torna", "")))


@app.post("/reinvesti")
def reinvesti():
    s = stato()
    c = centesimi(request.form.get("importo", ""))
    if s.get("ruolo") == "azienda" and c and c <= s["wallet"]["azienda"]:
        s["wallet"]["azienda"] -= c
        s.modified = True
        flash(f"Hai reinvestito {euro(c)}.")
    else:
        flash("Importo non valido o superiore al saldo del wallet.")
    return redirect(url_for("home", p="wallet"))


@app.post("/azzera")
def azzera():
    session.clear()
    return redirect(url_for("home"))


if __name__ == "__main__":
    app.run(debug=True)
