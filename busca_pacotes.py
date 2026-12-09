"""Authenticated package lookup across imported route history."""
import re
import json
import sqlite3
from datetime import date
from fastapi import Request, Form, HTTPException
from fastapi.responses import RedirectResponse
import hmac
import unicodedata

def install(app, auth, render, database_path):
    def ensure_contacts(conn):
        conn.execute("CREATE TABLE IF NOT EXISTS package_contacts (shipment_id TEXT PRIMARY KEY, phone TEXT NOT NULL)")
    def customer_key(value):
        return " ".join(unicodedata.normalize("NFC", str(value or "")).casefold().split())
    def ensure_customers(conn):
        conn.execute("CREATE TABLE IF NOT EXISTS customer_phones (name_key TEXT PRIMARY KEY, phone TEXT NOT NULL)")
    def package_customer(conn, shipment_id):
        keys = set()
        for (payload,) in conn.execute("SELECT payload FROM route_imports WHERE stage=2"):
            for p in json.loads(payload):
                if shipment_id in [str(x) for x in p.get("ids", [])]:
                    key = customer_key(p.get("cliente"))
                    if key:
                        keys.add(key)
        return next(iter(keys)) if len(keys)==1 else None
    @app.post("/buscar-pacote/telefone")
    def save_phone(request: Request, id: str=Form(...), phone: str=Form(""), token: str=Form(...)):
        auth(request)
        if not token or not hmac.compare_digest(token, request.session.get("csrf","")):
            raise HTTPException(403,"Token inválido")
        digits=re.sub(r"\D","",phone)
        if not re.fullmatch(r"\d{8,20}",id) or (phone.strip() and not (10<=len(digits)<=15 and re.fullmatch(r"[+\d ()-]+",phone.strip()))):
            raise HTTPException(400,"ID ou telefone inválido")
        with sqlite3.connect(database_path,timeout=10) as conn:
            ensure_contacts(conn)
            ensure_customers(conn)
            key = package_customer(conn, id)
            if key:
                if digits:
                    conn.execute("INSERT INTO customer_phones VALUES (?,?) ON CONFLICT(name_key) DO UPDATE SET phone=excluded.phone", (key,phone.strip()))
                else:
                    conn.execute("DELETE FROM customer_phones WHERE name_key=?", (key,))
                conn.execute("DELETE FROM package_contacts WHERE shipment_id=?", (id,))
            elif digits:
                conn.execute("INSERT INTO package_contacts VALUES (?,?) ON CONFLICT(shipment_id) DO UPDATE SET phone=excluded.phone",(id,phone.strip()))
            else:
                conn.execute("DELETE FROM package_contacts WHERE shipment_id=?",(id,))
        return RedirectResponse("/buscar-pacote?id="+id,303)
    @app.get("/buscar-pacote")
    def buscar_pacote(request: Request, id: str = ""):
        auth(request)
        shipment_id = id.strip()
        resultados = []
        mensagem = ""
        if shipment_id:
            if not re.fullmatch(r"\d{8,20}", shipment_id):
                mensagem = "Digite um ID de pacote válido (8 a 20 números)."
            else:
                try:
                    with sqlite3.connect(database_path, timeout=10) as conn:
                        conn.row_factory = sqlite3.Row
                        days = conn.execute("SELECT DISTINCT day FROM route_imports ORDER BY day DESC").fetchall()
                        # Reuse the map's matching logic, without inferring individual status from a stop match.
                        endpoint = next(r.endpoint for r in app.routes if getattr(r,"path",None)=="/api/rotas/{day}" and "GET" in getattr(r,"methods",set()))
                        for d in days:
                            day = d["day"]
                            for p in endpoint(request,date.fromisoformat(day))["paradas"]:
                                ids = p.get("ids",[])
                                initial = p.get("ids_iniciais",[])
                                if shipment_id not in ids and shipment_id not in initial:
                                    continue
                                statuses = p.get("statuses",[])
                                status = statuses[ids.index(shipment_id)] if shipment_id in ids and ids.index(shipment_id)<len(statuses) else None
                                hours = p.get("horarios") or {}
                                h = hours.get(("monday","tuesday","wednesday","thursday","friday","saturday","sunday")[date.fromisoformat(day).weekday()]) or {}
                                horario = "Fechado" if h.get("is_closed") else "Aberto 24 horas" if h.get("is_open_all_time") else " / ".join(str(x.get("from",""))+" às "+str(x.get("to","")) for x in h.get("open_hours_ranges",[]))
                                resultados.append(dict(shipment_id=shipment_id,address=p.get("endereco"),stop_sequence=p.get("numero"),total_shipments=p.get("quantidade"),zone_external_id=p.get("rota_inicial") or p.get("rota"),zone_name="",day=day,cliente=p.get("cliente"),motorista=p.get("motorista"),status=status,horario=horario,tipo=p.get("tipo_entrega"),referencia=p.get("referencia"),aproximado=shipment_id in initial and shipment_id not in ids))
                        if not resultados:
                            try:
                                registros=conn.execute("SELECT shipment_id,address,zone_external_id,zone_name,stop_sequence,total_shipments FROM synced_packages WHERE shipment_id=? ORDER BY last_seen DESC LIMIT 10",(shipment_id,)).fetchall()
                                resultados=[dict(r) for r in registros]
                            except sqlite3.OperationalError:
                                pass
                    if not resultados:
                        mensagem="Nenhum pacote encontrado nos arquivos importados ou sincronizados."
                except (sqlite3.Error,ValueError,KeyError,StopIteration):
                    mensagem="Não foi possível consultar o histórico de pacotes."
        telefone=""
        if resultados:
            with sqlite3.connect(database_path,timeout=10) as conn:
                ensure_contacts(conn)
                row=conn.execute("SELECT phone FROM package_contacts WHERE shipment_id=?",(shipment_id,)).fetchone()
                telefone=row[0] if row else ""
                ensure_customers(conn)
                key = package_customer(conn, shipment_id)
                if key:
                    customer = conn.execute("SELECT phone FROM customer_phones WHERE name_key=?", (key,)).fetchone()
                    if customer:
                        telefone = customer[0]
        return render(request,"buscar_pacote",pacote_id=shipment_id,resultados=resultados,mensagem=mensagem,telefone=telefone)
