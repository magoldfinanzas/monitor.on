import os
import json
import time
import datetime
import requests
import urllib3
import numpy as np
import pandas as pd
import scipy.optimize as optimize

# Desactivar advertencias SSL para consultas a APIs públicas locales (data912 / BCRA)
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# Tiempo de vida (TTL) de la caché en memoria (en segundos)
TTL_PRECIOS_SEG = 90       # Precios live de data912: 90 segundos
TTL_BCRA_SEG = 1800        # Series macro del BCRA (CER, REM, IPC, TAMAR): 30 minutos

# Diccionario simple de caché en memoria (sin clases ni decoradores)
_CACHE = {
    "precios": {"ts": 0.0, "data": None},
    "bcra": {"ts": 0.0, "fecha": None, "data": None},
}

# Feriados nacionales principales de Argentina (para liquidación T+1 y rezago CER -10 días hábiles)
FERIADOS_AR = {
    # 2026
    "2026-01-01", "2026-02-16", "2026-02-17", "2026-03-24", "2026-04-02", "2026-04-03",
    "2026-05-01", "2026-05-25", "2026-06-15", "2026-06-20", "2026-07-09", "2026-08-17",
    "2026-10-12", "2026-11-23", "2026-12-08", "2026-12-25",
    # 2027
    "2027-01-01", "2027-02-08", "2027-02-09", "2027-03-24", "2027-03-25", "2027-03-26",
    "2027-04-02", "2027-05-01", "2027-05-25", "2027-06-20", "2027-06-21", "2027-07-09",
    "2027-08-16", "2027-10-11", "2027-11-22", "2027-12-08", "2027-12-25",
}


def es_dia_habil(fecha):
    """Indica si una fecha es día hábil en Argentina (lunes a viernes y no feriado)."""
    return fecha.weekday() < 5 and fecha.isoformat() not in FERIADOS_AR


def sumar_dias_habiles(fecha, n=1):
    """Suma n días hábiles a una fecha (usado para calcular liquidación T+1)."""
    d = fecha
    restantes = n
    while restantes > 0:
        d += datetime.timedelta(days=1)
        if es_dia_habil(d):
            restantes -= 1
    return d


def restar_dias_habiles(fecha, n=10):
    """Resta n días hábiles a una fecha (usado para el rezago CER/TAMAR de 10 días hábiles)."""
    d = fecha
    restantes = n
    while restantes > 0:
        d -= datetime.timedelta(days=1)
        if es_dia_habil(d):
            restantes -= 1
    return d


def dias_30_360(d1, d2):
    """Calcula días bajo convención 30/360 (usada en prospectos MECON para intereses y TAMAR)."""
    day1 = min(d1.day, 30)
    day2 = 30 if (d2.day == 31 and day1 == 30) else min(d2.day, 30)
    return (d2.year - d1.year) * 360 + (d2.month - d1.month) * 30 + (day2 - day1)


def tna_a_tem_tamar(tna_pct):
    """Convierte TNA (%) a TEM (decimal) usando convención TAMAR (32/365 -> 30/32)."""
    return (1.0 + (tna_pct / 100.0) * (32.0 / 365.0)) ** (30.0 / 32.0) - 1.0


def tem_a_tna_tamar(tem_decimal):
    """Inversa de tna_a_tem_tamar: convierte TEM (decimal) a TNA (%)."""
    return (((1.0 + tem_decimal) ** (32.0 / 30.0) - 1.0) * (365.0 / 32.0)) * 100.0


def calcular_tir_y_duration_flujos(dias_y_flujos, precio):
    """Calcula TIR anual (%), Macaulay Duration y Modified Duration para bonos con múltiples flujos."""
    if not dias_y_flujos or precio <= 0:
        return None, None, None

    # Ecuación de valor presente neto para encontrar la TIR que iguala los flujos al precio
    def vp_neto(r):
        if r <= -0.99:
            return 1e12
        return sum(cf / ((1.0 + r) ** (d / 365.0)) for d, cf in dias_y_flujos) - precio

    try:
        tir = optimize.newton(vp_neto, 0.12, maxiter=1000)
    except Exception:
        try:
            tir = optimize.brentq(vp_neto, -0.50, 5.0, maxiter=1000)
        except Exception:
            return None, None, None

    mac_dur = sum((d / 365.0) * cf / ((1.0 + tir) ** (d / 365.0)) for d, cf in dias_y_flujos) / precio
    mod_dur = mac_dur / (1.0 + tir)
    return tir * 100.0, mac_dur, mod_dur


def _get_json(url, params=None, timeout=20):
    """Realiza un GET HTTP y devuelve la respuesta decodificada como JSON."""
    resp = requests.get(url, params=params, timeout=timeout, verify=False)
    resp.raise_for_status()
    return resp.json()


def obtener_precios_data912():
    """
    Trae precios live de letras (arg_notes), bonos (arg_bonds) y dólar MEP desde data912.
    Usa caché en memoria por TTL_PRECIOS_SEG para responder rápido en el servidor web.
    """
    ahora = time.time()
    entrada = _CACHE["precios"]
    if entrada["data"] is not None and (ahora - entrada["ts"]) < TTL_PRECIOS_SEG:
        return entrada["data"]

    notes = _get_json("https://data912.com/live/arg_notes")
    bonds = _get_json("https://data912.com/live/arg_bonds")

    mapa_notes = {x["symbol"]: x for x in notes if x.get("symbol")}
    mapa_bonds = {x["symbol"]: x for x in bonds if x.get("symbol")}

    # Dólar MEP: primero /live/mep; si está vacío (feriado/fin de semana), fallback AL30 / AL30D
    mep_valor = None
    mep_fuente = "data912/live/mep"
    try:
        mep_list = _get_json("https://data912.com/live/mep")
        if mep_list:
            vals = [x.get("close") or x.get("mark") or x.get("bid") for x in mep_list]
            vals = [v for v in vals if isinstance(v, (int, float)) and v > 0]
            if vals:
                mep_valor = float(np.median(vals))
    except Exception:
        pass

    if mep_valor is None:
        al30 = mapa_bonds.get("AL30", {}).get("c")
        al30d = mapa_bonds.get("AL30D", {}).get("c")
        if al30 and al30d and al30 > 0 and al30d > 0:
            mep_valor = float(al30 / al30d)
            mep_fuente = "AL30/AL30D (implícito)"

    resultado = (mapa_notes, mapa_bonds, mep_valor, mep_fuente)
    _CACHE["precios"] = {"ts": ahora, "data": resultado}
    return resultado


def obtener_cer_bcra(fecha_objetivo):
    """Consulta la serie diaria de CER (ID 30) en la API oficial del BCRA v4.0."""
    desde = (fecha_objetivo - datetime.timedelta(days=30)).isoformat()
    hasta = (fecha_objetivo + datetime.timedelta(days=20)).isoformat()
    data = _get_json(
        "https://api.bcra.gob.ar/estadisticas/v4.0/Monetarias/30",
        params={"Desde": desde, "Hasta": hasta, "Limit": 100},
    )
    detalle = data["results"][0]["detalle"]
    df_cer = pd.DataFrame(detalle)
    df_cer["fecha"] = pd.to_datetime(df_cer["fecha"])
    df_cer = df_cer.set_index("fecha").sort_index()
    cer_valor = float(df_cer.asof(pd.Timestamp(fecha_objetivo))["valor"])
    return cer_valor, df_cer


def obtener_inflacion_bcra():
    """
    Consulta en la API oficial del BCRA v4.0:
      - ID 29: REM mediana inflación próximos 12 meses (%) -> tasa mensual equivalente.
      - ID 27: Última variación mensual oficial del IPC (%).
    """
    res = {
        "rem_12m_anual": None,
        "rem_mensual": None,
        "rem_fecha": None,
        "ipc_mensual": None,
        "ipc_fecha": None,
    }
    try:
        d_rem = _get_json(
            "https://api.bcra.gob.ar/estadisticas/v4.0/Monetarias/29",
            params={"Limit": 1},
        )["results"][0]["detalle"]
        if d_rem:
            rem_anual = float(d_rem[0]["valor"])
            rem_mensual = ((1.0 + rem_anual / 100.0) ** (1.0 / 12.0) - 1.0) * 100.0
            res["rem_12m_anual"] = round(rem_anual, 2)
            res["rem_mensual"] = round(rem_mensual, 2)
            res["rem_fecha"] = d_rem[0]["fecha"]
    except Exception:
        pass

    try:
        d_ipc = _get_json(
            "https://api.bcra.gob.ar/estadisticas/v4.0/Monetarias/27",
            params={"Limit": 1},
        )["results"][0]["detalle"]
        if d_ipc:
            res["ipc_mensual"] = round(float(d_ipc[0]["valor"]), 2)
            res["ipc_fecha"] = d_ipc[0]["fecha"]
    except Exception:
        pass

    return res


def obtener_tamar_bcra(fecha_desde, fecha_hasta):
    """Consulta la serie diaria de TAMAR bancos privados TNA (ID 44) en la API del BCRA v4.0."""
    data = _get_json(
        "https://api.bcra.gob.ar/estadisticas/v4.0/Monetarias/44",
        params={"Desde": fecha_desde.isoformat(), "Hasta": fecha_hasta.isoformat(), "Limit": 2000},
    )
    detalle = data["results"][0]["detalle"]
    df_tamar = pd.DataFrame(detalle)
    df_tamar["fecha"] = pd.to_datetime(df_tamar["fecha"])
    df_tamar = df_tamar.set_index("fecha").sort_index()
    ultimo_val = float(df_tamar["valor"].iloc[-1])
    ultima_fecha = df_tamar.index[-1].date().isoformat()
    return ultimo_val, ultima_fecha, df_tamar


def obtener_banda_superior_bcra(fecha_liq):
    """
    Consulta la serie diaria de la Banda Cambiaria Superior (ID 1188) en la API del BCRA v4.0.
    Devuelve el valor a la fecha de liquidación, el último punto oficial publicado y la serie corta.
    """
    res = {
        "banda_sup_hoy": None,
        "banda_sup_ult_fecha": None,
        "banda_sup_ult_valor": None,
        "banda_sup_serie": [],
    }
    try:
        desde = (fecha_liq - datetime.timedelta(days=15)).isoformat()
        hasta = (fecha_liq + datetime.timedelta(days=60)).isoformat()
        data = _get_json(
            "https://api.bcra.gob.ar/estadisticas/v4.0/Monetarias/1188",
            params={"Desde": desde, "Hasta": hasta, "Limit": 200},
        )
        detalle = data["results"][0]["detalle"]
        if detalle:
            df_banda = pd.DataFrame(detalle)
            df_banda["fecha"] = pd.to_datetime(df_banda["fecha"])
            df_banda = df_banda.set_index("fecha").sort_index()

            # Valor oficial de la banda a la fecha de liquidación (último dato <= fecha_liq)
            val_hoy = df_banda.asof(pd.Timestamp(fecha_liq))["valor"]
            if pd.notna(val_hoy):
                res["banda_sup_hoy"] = round(float(val_hoy), 2)

            # Último valor oficial publicado por el BCRA (ej. fin de mes en curso)
            res["banda_sup_ult_fecha"] = df_banda.index[-1].date().isoformat()
            res["banda_sup_ult_valor"] = round(float(df_banda["valor"].iloc[-1]), 2)

            # Serie oficial corta desde 5 días antes de la liquidación para vencimientos cercanos
            fecha_corte = pd.Timestamp(fecha_liq - datetime.timedelta(days=5))
            df_reciente = df_banda[df_banda.index >= fecha_corte]
            res["banda_sup_serie"] = [
                {"fecha": idx.date().isoformat(), "valor": round(float(row["valor"]), 2)}
                for idx, row in df_reciente.iterrows()
            ]
    except Exception:
        pass

    return res


def obtener_plazo_fijo_bcra():
    """
    Obtiene la tasa minorista de Plazo Fijo 30 días promediando el Top 10 de bancos
    publicado por el BCRA (plazos-fijos.php). Si falla o viene vacío, usa como fallback
    la serie ID 12 del BCRA (etiquetada como 'mayorista').
    """
    res = {
        "pf_30d_tna": None,
        "pf_30d_tem": None,
        "pf_30d_fecha": None,
        "pf_30d_fuente": None,
    }

    # Fuente principal: comparador oficial de Plazos Fijos Online del BCRA (Top 10 bancos)
    try:
        data_pf = _get_json(
            "https://www.bcra.gob.ar/api/endpoints/plazos-fijos.php",
            timeout=15,
        )
        top10 = data_pf.get("top10", []) if isinstance(data_pf, dict) else []
        tasas = [
            float(x["tasa_con_relacion"])
            for x in top10
            if x.get("tasa_con_relacion") and float(x["tasa_con_relacion"]) > 0
        ]
        if tasas:
            tna = float(np.mean(tasas))
            tem = tna * (30.0 / 365.0)
            res["pf_30d_tna"] = round(tna, 2)
            res["pf_30d_tem"] = round(tem, 2)
            res["pf_30d_fecha"] = datetime.date.today().isoformat()
            res["pf_30d_fuente"] = "promedio top 10 bancos"
            return res
    except Exception:
        pass

    # Fallback: serie ID 12 del BCRA (promedio ponderado del sistema, incluye mayoristas)
    try:
        data = _get_json(
            "https://api.bcra.gob.ar/estadisticas/v4.0/Monetarias/12",
            params={"Limit": 1},
        )
        detalle = data["results"][0]["detalle"]
        if detalle:
            tna = float(detalle[0]["valor"])
            tem = tna * (30.0 / 365.0)
            res["pf_30d_tna"] = round(tna, 2)
            res["pf_30d_tem"] = round(tem, 2)
            res["pf_30d_fecha"] = detalle[0]["fecha"]
            res["pf_30d_fuente"] = "mayorista"
    except Exception:
        pass

    return res


def obtener_macro_bcra_con_cache(hoy, fecha_liq, fecha_cer_liq, desde_tamar):
    """
    Agrupa las 6 consultas al BCRA (CER, REM, IPC, TAMAR, Banda Superior y Plazo Fijo 30d)
    con caché de 30 minutos para evitar demoras y no sobrecargar la API pública del BCRA.
    """
    ahora = time.time()
    clave_fecha = (hoy.isoformat(), fecha_liq.isoformat(), fecha_cer_liq.isoformat())
    entrada = _CACHE["bcra"]
    if (
        entrada["data"] is not None
        and entrada["fecha"] == clave_fecha
        and (ahora - entrada["ts"]) < TTL_BCRA_SEG
    ):
        return entrada["data"]

    cer_liq, df_cer = obtener_cer_bcra(fecha_cer_liq)
    cer_hoy = float(df_cer.asof(pd.Timestamp(hoy))["valor"])
    inf_bcra = obtener_inflacion_bcra()
    tamar_bcra_tna, tamar_bcra_fecha, df_tamar = obtener_tamar_bcra(desde_tamar, hoy)
    banda_bcra = obtener_banda_superior_bcra(fecha_liq)
    pf_bcra = obtener_plazo_fijo_bcra()

    resultado = (cer_liq, cer_hoy, inf_bcra, tamar_bcra_tna, tamar_bcra_fecha, df_tamar, banda_bcra, pf_bcra)
    _CACHE["bcra"] = {"ts": ahora, "fecha": clave_fecha, "data": resultado}
    return resultado


def cargar_condiciones(ruta_json=None):
    """Lee el archivo condiciones_pesos.json con las condiciones fijas de emisión de cada instrumento."""
    if ruta_json is None:
        ruta_json = os.path.join(os.path.dirname(__file__), "condiciones_pesos.json")
    with open(ruta_json, "r", encoding="utf-8") as f:
        return json.load(f)


def obtener_datos_pesos(inflacion_ref_mensual=None, tamar_ref_tna=None, liquidacion_t1=True):
    """
    Función principal llamada desde servidor_ppal.py (/api/bonos-pesos).
    Combina condiciones_pesos.json + precios live (data912) + CER / REM / IPC / TAMAR live (BCRA).
    Devuelve un diccionario JSON con 6 claves raíz:
      referencias, instrumentos, breakevens, diferenciales_cer_fija, breakevens_tamar, tamar_hist_12m.
    """
    hoy = datetime.date.today()
    fecha_liq = sumar_dias_habiles(hoy, 1) if liquidacion_t1 else hoy
    fecha_cer_liq = restar_dias_habiles(fecha_liq, 10)

    condiciones = cargar_condiciones()

    # Rango de inicio para descargar la serie histórica de TAMAR (cubre emisión más antigua o 1 año)
    fechas_emi_tamar = [
        datetime.date.fromisoformat(x["fecha_emision"])
        for x in condiciones["instrumentos"]
        if x.get("tipo") == "TAMAR" and x.get("fecha_emision")
    ]
    desde_tamar = min(
        hoy - datetime.timedelta(days=375),
        (min(fechas_emi_tamar) - datetime.timedelta(days=25)) if fechas_emi_tamar else (hoy - datetime.timedelta(days=375)),
    )

    # Descargamos precios live (caché 90 s) y variables macro BCRA (caché 30 min)
    mapa_notes, mapa_bonds, mep_valor, mep_fuente = obtener_precios_data912()
    cer_liq, cer_hoy, inf_bcra, tamar_bcra_tna, tamar_bcra_fecha, df_tamar, banda_bcra, pf_bcra = obtener_macro_bcra_con_cache(
        hoy, fecha_liq, fecha_cer_liq, desde_tamar
    )

    # Definimos TAMAR de referencia (manual o vigente del BCRA)
    if tamar_ref_tna is not None:
        tamar_ref = float(tamar_ref_tna)
        tamar_fuente = "Manual"
    else:
        tamar_ref = tamar_bcra_tna
        tamar_fuente = f"BCRA ({tamar_bcra_fecha})"
    tamar_ref_tem = tna_a_tem_tamar(tamar_ref) * 100.0

    # Definimos inflación mensual de referencia (manual, REM BCRA, último IPC o default)
    if inflacion_ref_mensual is not None:
        inf_ref = float(inflacion_ref_mensual)
        inf_fuente = "Manual"
    elif inf_bcra["rem_mensual"] is not None:
        inf_ref = inf_bcra["rem_mensual"]
        inf_fuente = f"REM BCRA ({inf_bcra['rem_12m_anual']:.1f}% 12m)"
    elif inf_bcra["ipc_mensual"] is not None:
        inf_ref = inf_bcra["ipc_mensual"]
        inf_fuente = f"Último IPC ({inf_bcra['ipc_fecha'][:7]})"
    else:
        inf_ref = 2.0
        inf_fuente = "Default (sin conexión BCRA)"

    instrumentos_out = []

    # Recorremos los instrumentos vigentes y calculamos sus métricas según su familia
    for item in condiciones["instrumentos"]:
        ticker = item["ticker"]
        tipo = item["tipo"]
        vto = datetime.date.fromisoformat(item["fecha_vto"])
        dias_vto = (vto - fecha_liq).days
        if dias_vto <= 0:
            continue

        # Buscamos la cotización en su panel principal con fallback al panel alternativo
        fuente = mapa_notes if item.get("fuente_precio") == "arg_notes" else mapa_bonds
        cotiz = fuente.get(ticker) or mapa_bonds.get(ticker) or mapa_notes.get(ticker)
        if not cotiz or not cotiz.get("c") or cotiz["c"] <= 0:
            continue

        precio = float(cotiz["c"])
        pct_change = cotiz.get("pct_change")
        q_op = cotiz.get("q_op") or 0

        fila = {
            "ticker": ticker,
            "tipo": tipo,
            "subtipo": item.get("subtipo", tipo),
            "fecha_vto": item["fecha_vto"],
            "dias_vto": dias_vto,
            "duration": round(dias_vto / 365.0, 2),
            "precio": round(precio, 3),
            "variacion_pct": round(float(pct_change), 2) if pct_change is not None else None,
            "q_op": int(q_op),
        }

        if tipo in ("LECAP", "BONCAP"):
            # Instrumentos a tasa fija bullet: calculamos TEA, TEM, TNA y dólar MEP breakeven
            pago_final = float(item["pago_final"])
            factor = pago_final / precio
            tea = (factor ** (365.0 / dias_vto) - 1.0) * 100.0
            tem = (factor ** (30.0 / dias_vto) - 1.0) * 100.0
            tna = ((factor - 1.0) * (365.0 / dias_vto)) * 100.0
            mod_dur = (dias_vto / 365.0) / (1.0 + tea / 100.0)

            fila.update({
                "pago_final": pago_final,
                "tea": round(tea, 2),
                "tem": round(tem, 2),
                "tna": round(tna, 2),
                "tir_real": None,
                "tem_equiv_fija": None,
                "tea_equiv_fija": None,
                "valor_tecnico": None,
                "paridad": None,
                "valor_residual": 100.0,
                "mod_duration": round(mod_dur, 2),
                "mep_breakeven": round(mep_valor * factor, 2) if mep_valor else None,
                "colchon_mep_pct": round((factor - 1.0) * 100.0, 2) if mep_valor else None,
            })

        elif tipo == "CER_CERO":
            # CER cupón cero (LECER/BONCER): valor técnico ajustado por CER (-10dh) y TIR real
            cer_emi = float(item["cer_emision"])
            vt = 100.0 * (cer_liq / cer_emi)
            paridad = (precio / vt) * 100.0
            tir_real = ((vt / precio) ** (365.0 / dias_vto) - 1.0) * 100.0
            tem_real = ((1.0 + tir_real / 100.0) ** (30.0 / 365.0) - 1.0) * 100.0
            mod_dur = (dias_vto / 365.0) / (1.0 + tir_real / 100.0)

            # Tasa fija equivalente (TEM y TEA) asumiendo la inflación mensual de referencia
            tem_equiv_fija = ((1.0 + tem_real / 100.0) * (1.0 + inf_ref / 100.0) - 1.0) * 100.0
            inf_anual_ref = (1.0 + inf_ref / 100.0) ** (365.0 / 30.0) - 1.0
            tea_equiv_fija = ((1.0 + tir_real / 100.0) * (1.0 + inf_anual_ref) - 1.0) * 100.0

            fila.update({
                "pago_final": None,
                "tea": None,
                "tem": round(tem_real, 2),
                "tna": None,
                "tir_real": round(tir_real, 2),
                "tem_equiv_fija": round(tem_equiv_fija, 2),
                "tea_equiv_fija": round(tea_equiv_fija, 2),
                "valor_tecnico": round(vt, 2),
                "paridad": round(paridad, 2),
                "mod_duration": round(mod_dur, 2),
                "valor_residual": 100.0,
                "mep_breakeven": None,
                "colchon_mep_pct": None,
            })

        elif tipo == "CER_CUPON":
            # CER con cupones y amortizaciones (TX28, TX31, DICP, PARP): TIR real sobre flujos ajustados
            cer_emi = float(item["cer_emision"])
            factor_cer = cer_liq / cer_emi
            factor_cap = float(item.get("factor_capitalizacion", 1.0))
            flujos_base = item.get("flujos_base", [])

            pasados = []
            futuros = []
            for fl in flujos_base:
                f_pago = datetime.date.fromisoformat(fl["fecha"])
                if f_pago > fecha_liq:
                    futuros.append((f_pago, float(fl["interes"]), float(fl["amortizacion"])))
                else:
                    pasados.append((f_pago, float(fl["interes"]), float(fl["amortizacion"])))

            if not futuros:
                continue

            dias_y_flujos = [
                ((f_pago - fecha_liq).days, (inter + amort) * factor_cer)
                for f_pago, inter, amort in futuros
            ]
            tir_real, mac_dur, mod_dur = calcular_tir_y_duration_flujos(dias_y_flujos, precio)
            if tir_real is None:
                continue

            # Valor Residual remanente e intereses corridos del cupón vigente (30/360)
            vr_base = sum(amort for _, _, amort in futuros)
            vr_pct = vr_base / factor_cap

            prox_fecha, prox_inter, _ = futuros[0]
            if pasados:
                f_prev = pasados[-1][0]
                d_per = max(dias_30_360(f_prev, prox_fecha), 1)
                d_cor = max(dias_30_360(f_prev, fecha_liq), 0)
                inter_corrido_base = prox_inter * (d_cor / d_per)
            else:
                inter_corrido_base = 0.0

            vt = (vr_base + inter_corrido_base) * factor_cer
            paridad = (precio / vt) * 100.0
            tem_real = ((1.0 + tir_real / 100.0) ** (30.0 / 365.0) - 1.0) * 100.0
            tem_equiv_fija = ((1.0 + tem_real / 100.0) * (1.0 + inf_ref / 100.0) - 1.0) * 100.0
            inf_anual_ref = (1.0 + inf_ref / 100.0) ** (365.0 / 30.0) - 1.0
            tea_equiv_fija = ((1.0 + tir_real / 100.0) * (1.0 + inf_anual_ref) - 1.0) * 100.0

            fila.update({
                "duration": round(mac_dur, 2),
                "pago_final": None,
                "tea": None,
                "tem": round(tem_real, 2),
                "tna": None,
                "tir_real": round(tir_real, 2),
                "tem_equiv_fija": round(tem_equiv_fija, 2),
                "tea_equiv_fija": round(tea_equiv_fija, 2),
                "valor_tecnico": round(vt, 2),
                "paridad": round(paridad, 2),
                "mod_duration": round(mod_dur, 2),
                "valor_residual": round(vr_pct, 2),
                "cupon_real_anual": item.get("cupon_real_anual"),
                "mep_breakeven": None,
                "colchon_mep_pct": None,
            })

        elif tipo == "TAMAR":
            # Bonos/letras TAMAR (LEMAR/BOTAMAR): devengado histórico real + proyección a tamar_ref
            emi = datetime.date.fromisoformat(item["fecha_emision"])
            margen_tna = float(item["margen_tna"])

            f_ini_lag = restar_dias_habiles(emi, 10)
            sub_tamar = df_tamar.loc[pd.Timestamp(f_ini_lag):pd.Timestamp(fecha_cer_liq), "valor"]
            tamar_hist_prom = float(sub_tamar.mean()) if not sub_tamar.empty else tamar_bcra_tna

            d_360_dev = dias_30_360(emi, fecha_liq)
            d_360_tot = dias_30_360(emi, vto)
            d_cal_dev = max((fecha_liq - emi).days, 0)
            d_cal_tot = max((vto - emi).days, 1)

            # Valor Técnico acumulado hasta la liquidación
            tem_dev = tna_a_tem_tamar(tamar_hist_prom + margen_tna)
            vt = 100.0 * ((1.0 + tem_dev) ** (d_360_dev / 30.0))
            paridad = (precio / vt) * 100.0

            # Pago final proyectado combinando días devengados reales + remanentes a tamar_ref
            tamar_prom_proj = (tamar_hist_prom * d_cal_dev + tamar_ref * dias_vto) / d_cal_tot
            tem_proj_emision = tna_a_tem_tamar(tamar_prom_proj + margen_tna)
            pago_proy = 100.0 * ((1.0 + tem_proj_emision) ** (d_360_tot / 30.0))

            factor = pago_proy / precio
            tem_mkt = (factor ** (30.0 / dias_vto) - 1.0) * 100.0
            tea_mkt = (factor ** (365.0 / dias_vto) - 1.0) * 100.0
            tna_mkt = ((factor - 1.0) * (365.0 / dias_vto)) * 100.0
            tna_equiv_tamar = tem_a_tna_tamar(tem_mkt / 100.0)
            margen_implicito = tna_equiv_tamar - tamar_ref
            mod_dur = (dias_vto / 365.0) / (1.0 + tea_mkt / 100.0)

            fila.update({
                "pago_final": round(pago_proy, 2),
                "tea": round(tea_mkt, 2),
                "tem": round(tem_mkt, 2),
                "tna": round(tna_mkt, 2),
                "tir_real": None,
                "tem_equiv_fija": None,
                "tea_equiv_fija": None,
                "valor_tecnico": round(vt, 2),
                "paridad": round(paridad, 2),
                "valor_residual": 100.0,
                "mod_duration": round(mod_dur, 2),
                "margen_emision": round(margen_tna, 2),
                "margen_implicito_tamar": round(margen_implicito, 2),
                "tamar_hist_prom": round(tamar_hist_prom, 2),
                "_d_360_tot": d_360_tot,
                "_d_cal_dev": d_cal_dev,
                "_d_cal_tot": d_cal_tot,
                "mep_breakeven": round(mep_valor * factor, 2) if mep_valor else None,
                "colchon_mep_pct": round((factor - 1.0) * 100.0, 2) if mep_valor else None,
            })

        instrumentos_out.append(fila)

    instrumentos_out.sort(key=lambda x: x["dias_vto"])

    # --- Cálculo de Inflación Breakeven (Tasa Fija vs Curva CER interpolada, excluyendo < 35d) ---
    cer_curva = sorted(
        [x for x in instrumentos_out if x["tipo"] == "CER_CERO" and x["dias_vto"] >= 35],
        key=lambda x: x["dias_vto"],
    )
    breakevens = []
    if len(cer_curva) >= 2:
        cer_dias = np.array([x["dias_vto"] for x in cer_curva], dtype=float)
        cer_tirs = np.array([x["tir_real"] for x in cer_curva], dtype=float)

        for x in instrumentos_out:
            if x["tipo"] in ("LECAP", "BONCAP") and x["dias_vto"] >= 35:
                tir_cer_interp = float(np.interp(x["dias_vto"], cer_dias, cer_tirs))
                tem_cer_interp = (1.0 + tir_cer_interp / 100.0) ** (30.0 / 365.0) - 1.0
                tem_fija = x["tem"] / 100.0
                inf_be_mensual = ((1.0 + tem_fija) / (1.0 + tem_cer_interp) - 1.0) * 100.0
                inf_be_anual = ((1.0 + inf_be_mensual / 100.0) ** 12 - 1.0) * 100.0

                cer_par = min(cer_curva, key=lambda c: abs(c["dias_vto"] - x["dias_vto"]))
                dif_dias = cer_par["dias_vto"] - x["dias_vto"]

                breakevens.append({
                    "ticker_fija": x["ticker"],
                    "tipo_fija": x["tipo"],
                    "fecha_vto": x["fecha_vto"],
                    "dias_vto": x["dias_vto"],
                    "tem_fija": x["tem"],
                    "tir_cer_interp": round(tir_cer_interp, 2),
                    "cer_cercano": cer_par["ticker"],
                    "cer_cercano_vto": cer_par["fecha_vto"],
                    "cer_cercano_tir": cer_par["tir_real"],
                    "cer_cercano_dif_dias": dif_dias,
                    "inflacion_be_mensual": round(inf_be_mensual, 2),
                    "inflacion_be_anual": round(inf_be_anual, 2),
                    "conviene": "Tasa Fija" if inf_be_mensual > inf_ref else "CER",
                })

    # --- Diferencial de rendimiento: CER (>= 35d) vs bono Tasa Fija homólogo (dif <= 35 días) ---
    fija_lista = [x for x in instrumentos_out if x["tipo"] in ("LECAP", "BONCAP") and x.get("tem") is not None]
    diferenciales_cer_fija = []
    if fija_lista:
        for cer in [x for x in instrumentos_out if x["tipo"] == "CER_CERO" and x["dias_vto"] >= 35]:
            homologo = min(fija_lista, key=lambda f: abs(f["dias_vto"] - cer["dias_vto"]))
            dif_dias = cer["dias_vto"] - homologo["dias_vto"]
            if abs(dif_dias) <= 35:
                spread_tem = cer["tem_equiv_fija"] - homologo["tem"]
                spread_tea = cer["tea_equiv_fija"] - homologo["tea"]
                diferenciales_cer_fija.append({
                    "ticker_cer": cer["ticker"],
                    "vto_cer": cer["fecha_vto"],
                    "ticker_fija": homologo["ticker"],
                    "vto_fija": homologo["fecha_vto"],
                    "dif_dias": dif_dias,
                    "tem_cer_equiv": cer["tem_equiv_fija"],
                    "tem_fija": homologo["tem"],
                    "spread_tem": round(spread_tem, 2),
                    "spread_tea": round(spread_tea, 2),
                })

    # --- TAMAR Breakeven: TAMAR TNA futura promedio que empata la curva Tasa Fija ---
    breakevens_tamar = []
    if len(fija_lista) >= 2:
        fija_ord = sorted(fija_lista, key=lambda f: f["dias_vto"])
        fija_dias_arr = np.array([f["dias_vto"] for f in fija_ord], dtype=float)
        fija_tems_arr = np.array([f["tem"] for f in fija_ord], dtype=float)
        max_dias_fija = float(fija_dias_arr[-1])

        for tm in [x for x in instrumentos_out if x["tipo"] == "TAMAR"]:
            homologo = min(fija_ord, key=lambda f: abs(f["dias_vto"] - tm["dias_vto"]))
            dif_dias = tm["dias_vto"] - homologo["dias_vto"]
            if tm["dias_vto"] <= max_dias_fija + 15:
                tem_fija_obj = float(np.interp(tm["dias_vto"], fija_dias_arr, fija_tems_arr))
                pago_empate = tm["precio"] * ((1.0 + tem_fija_obj / 100.0) ** (tm["dias_vto"] / 30.0))
                tem_tot_empate = (pago_empate / 100.0) ** (30.0 / tm["_d_360_tot"]) - 1.0
                tna_tot_empate = tem_a_tna_tamar(tem_tot_empate)
                avg_tamar_empate = tna_tot_empate - tm["margen_emision"]
                tamar_be_futura = (
                    avg_tamar_empate * tm["_d_cal_tot"] - tm["tamar_hist_prom"] * tm["_d_cal_dev"]
                ) / tm["dias_vto"]

                breakevens_tamar.append({
                    "ticker_tamar": tm["ticker"],
                    "subtipo": tm["subtipo"],
                    "fecha_vto": tm["fecha_vto"],
                    "dias_vto": tm["dias_vto"],
                    "tem_tamar_proy": tm["tem"],
                    "margen_emision": tm["margen_emision"],
                    "fija_homologa": homologo["ticker"],
                    "fija_homologa_vto": homologo["fecha_vto"],
                    "dif_dias": dif_dias,
                    "tem_fija_interp": round(tem_fija_obj, 2),
                    "tamar_be_tna": round(tamar_be_futura, 2),
                    "conviene": "TAMAR" if tamar_be_futura < tamar_ref else "Tasa Fija",
                })

    # Quitamos los campos auxiliares internos antes de serializar a JSON
    for x in instrumentos_out:
        for k in ("_d_360_tot", "_d_cal_dev", "_d_cal_tot"):
            x.pop(k, None)

    # Histórico de últimos 365 días de TAMAR TNA para el gráfico de evolución
    hace_1_anio = pd.Timestamp(hoy - datetime.timedelta(days=365))
    df_tamar_12m = df_tamar[df_tamar.index >= hace_1_anio]
    tamar_hist_12m = [
        {"fecha": idx.date().isoformat(), "tna": round(float(row["valor"]), 2)}
        for idx, row in df_tamar_12m.iterrows()
    ]

    referencias = {
        "fecha_consulta": hoy.isoformat(),
        "fecha_liquidacion": fecha_liq.isoformat(),
        "fecha_cer_aplicado": fecha_cer_liq.isoformat(),
        "cer_hoy": round(cer_hoy, 4),
        "cer_liquidacion_10dh": round(cer_liq, 4),
        "mep": round(mep_valor, 2) if mep_valor else None,
        "mep_fuente": mep_fuente,
        "inflacion_ref_mensual": round(inf_ref, 2),
        "inflacion_ref_fuente": inf_fuente,
        "rem_12m_anual": inf_bcra["rem_12m_anual"],
        "rem_mensual": inf_bcra["rem_mensual"],
        "rem_fecha": inf_bcra["rem_fecha"],
        "ipc_mensual": inf_bcra["ipc_mensual"],
        "ipc_fecha": inf_bcra["ipc_fecha"],
        "tamar_ref_tna": round(tamar_ref, 2),
        "tamar_ref_tem": round(tamar_ref_tem, 2),
        "tamar_ref_fuente": tamar_fuente,
        "tamar_bcra_tna": round(tamar_bcra_tna, 2),
        "tamar_bcra_fecha": tamar_bcra_fecha,
        "banda_sup_hoy": banda_bcra["banda_sup_hoy"],
        "banda_sup_ult_fecha": banda_bcra["banda_sup_ult_fecha"],
        "banda_sup_ult_valor": banda_bcra["banda_sup_ult_valor"],
        "banda_sup_serie": banda_bcra["banda_sup_serie"],
        "pf_30d_tna": pf_bcra["pf_30d_tna"],
        "pf_30d_tem": pf_bcra["pf_30d_tem"],
        "pf_30d_fecha": pf_bcra["pf_30d_fecha"],
        "pf_30d_fuente": pf_bcra["pf_30d_fuente"],
    }

    return {
        "referencias": referencias,
        "instrumentos": instrumentos_out,
        "breakevens": breakevens,
        "diferenciales_cer_fija": diferenciales_cer_fija,
        "breakevens_tamar": breakevens_tamar,
        "tamar_hist_12m": tamar_hist_12m,
    }
