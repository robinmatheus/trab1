#!/usr/bin/env python3
"""
Agente SNMP pass_persist para a HOME-MONITOR-MIB.

Protocolo pass_persist do Net-SNMP:
    https://www.net-snmp.org/docs/man/snmpd.conf.html (secao "pass_persist")

Modos de uso:
    - sem argumentos: roda em loop lendo comandos do stdin (modo pass_persist)
    - -g <OID>:       get  unico via linha de comando (modo pass / debug)
    - -n <OID>:       getnext unico via linha de comando
    - -s <OID> <tipo> <valor>: set unico via linha de comando

Configuracao no snmpd.conf:
    pass_persist .1.3.6.1.4.1.9999 /usr/bin/python3 \\
        /caminho/para/home_monitor_agent.py

Valores sao gerados dinamicamente:
    - externalTemperature / externalHumidity: simulacao senoidal (ciclo
      acelerado para laboratorio) + ruido.
    - systemUptime: cresce com o tempo desde o primeiro start.
    - roomTable: cada comodo tem offsets caracteristicos + ruido; a
      ocupacao varia probabilisticamente.
    - Atuadores: estados podem ser alterados via SNMP SET ou pela logica
      automatica baseada nos setpoints min/max.
    - Contadores: incrementam quando o estado correspondente muda 0 -> 1.
    - deviceIpAddress: lido da interface de rede real.
    - sensorFailureAlarm / lastAlarmDescription: reavaliados a cada ~30s
      com pequena probabilidade de gerar alarme.

Estado persistente em /tmp/home_monitor_state.json.
Log de debug em /tmp/home_monitor_agent.log.
"""

import json
import logging
import math
import os
import random
import socket
import sys
import time
from pathlib import Path

# ============================================================
# Configuracao
# ============================================================

OID_BASE = ".1.3.6.1.4.1.9999"  # homeMonitorMib

STATE_FILE = "/tmp/home_monitor_state.json"
LOG_FILE = "/tmp/home_monitor_agent.log"


def _env_float(name: str, default: float, minimum=None) -> float:
    try:
        value = float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default
    if minimum is not None:
        return max(minimum, value)
    return value


# Parametros da simulacao. Os defaults fazem um "dia" durar 5 minutos,
# suficiente para cruzar setpoints e triggers durante uma demonstracao.
SIM_DAY_SECONDS = _env_float("HM_SIM_DAY_SECONDS", 300.0, minimum=30.0)
TEMP_BASE_C = _env_float("HM_TEMP_BASE_C", 25.0)
TEMP_AMPLITUDE_C = _env_float("HM_TEMP_AMPLITUDE_C", 12.0, minimum=0.0)
TEMP_NOISE_C = _env_float("HM_TEMP_NOISE_C", 2.0, minimum=0.0)
HUMIDITY_BASE_P = _env_float("HM_HUMIDITY_BASE_P", 60.0)
HUMIDITY_TEMP_FACTOR = _env_float("HM_HUMIDITY_TEMP_FACTOR", 2.2, minimum=0.0)
HUMIDITY_NOISE_P = _env_float("HM_HUMIDITY_NOISE_P", 6.0, minimum=0.0)
SENSOR_CACHE_SECONDS = _env_float("HM_SENSOR_CACHE_SECONDS", 5.0, minimum=1.0)
CONTROL_CHECK_SECONDS = _env_float("HM_CONTROL_CHECK_SECONDS", 5.0, minimum=1.0)

# Comodos fixos servidos pela roomTable (objeto tabular da MIB).
# As salas internas acompanham a externa com menor amplitude, simulando
# inercia termica, ventilacao e caracteristicas de uso de cada comodo.
ROOMS = [
    {
        "index": 1,
        "name": "Sala",
        "temp_bias_dC": -10,
        "temp_sensitivity": 0.45,
        "ac_effect_dC": -20,
        "hum_bias_dP": 20,
        "hum_sensitivity": 0.55,
    },
    {
        "index": 2,
        "name": "Quarto",
        "temp_bias_dC": -25,
        "temp_sensitivity": 0.35,
        "ac_effect_dC": -30,
        "hum_bias_dP": 45,
        "hum_sensitivity": 0.45,
    },
    {
        "index": 3,
        "name": "Cozinha",
        "temp_bias_dC": 25,
        "temp_sensitivity": 0.60,
        "ac_effect_dC": -8,
        "hum_bias_dP": 80,
        "hum_sensitivity": 0.70,
    },
]

DEFAULT_STATE = {
    "airConditionerState": 0,                # off
    "humidifierState": 0,                    # off
    "setTempMax": 300,                       # 30,0 C
    "setTempMin": 220,                       # 22,0 C
    "setHumidityMax": 700,                   # 70,0 %
    "setHumidityMin": 450,                   # 45,0 %
    "deviceName": "HomeMonitor-01",
    "airConditionerActivationCount": 0,
    "humidifierActivationCount": 0,
    "startTime": 0.0,
    "sensorFailureAlarm": 2,                 # TruthValue: 1=true, 2=false
    "lastAlarmDescription": "",
    "_lastFaultCheck": 0.0,
    "_lastControlCheck": 0.0,
}

logging.basicConfig(
    filename=LOG_FILE,
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("home_monitor")


# ============================================================
# Estado persistente
# ============================================================

def load_state() -> dict:
    state = dict(DEFAULT_STATE)
    if Path(STATE_FILE).exists():
        try:
            with open(STATE_FILE) as f:
                state.update(json.load(f))
        except Exception as e:
            log.warning("erro lendo estado: %s; recriando", e)
    if not state.get("startTime"):
        state["startTime"] = time.time()
        save_state(state)
    return state


def save_state(state: dict) -> None:
    try:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(state, f, indent=2)
        Path(tmp).replace(STATE_FILE)
    except Exception as e:
        log.error("erro salvando estado: %s", e)


# ============================================================
# Simulacao dinamica
# ============================================================

_ENV_CACHE = {"ts": 0.0, "temp_dC": 0, "humidity_dP": 0}


def _refresh_environment() -> None:
    now = time.time()
    if now - _ENV_CACHE["ts"] < SENSOR_CACHE_SECONDS:
        return

    virtual_hour = ((now % SIM_DAY_SECONDS) / SIM_DAY_SECONDS) * 24.0
    base_c = TEMP_BASE_C + TEMP_AMPLITUDE_C * math.sin(
        2 * math.pi * (virtual_hour - 8) / 24.0
    )
    temp_c = max(-20.0, base_c + random.uniform(-TEMP_NOISE_C, TEMP_NOISE_C))

    humidity = (
        HUMIDITY_BASE_P
        - (temp_c - TEMP_BASE_C) * HUMIDITY_TEMP_FACTOR
        + random.uniform(-HUMIDITY_NOISE_P, HUMIDITY_NOISE_P)
    )
    humidity = max(10.0, min(100.0, humidity))

    _ENV_CACHE.update({
        "ts": now,
        "temp_dC": max(0, int(round(temp_c * 10))),
        "humidity_dP": int(round(humidity * 10)),
    })


def _external_temp_dC() -> int:
    """Temperatura externa em decimos de grau Celsius."""
    _refresh_environment()
    return _ENV_CACHE["temp_dC"]


def _external_humidity_dP() -> int:
    """Umidade externa em decimos de porcentagem (inversa a temperatura)."""
    _refresh_environment()
    return _ENV_CACHE["humidity_dP"]


def _room_temp_dC(room: dict, state: dict) -> int:
    external_delta = _external_temp_dC() - int(round(TEMP_BASE_C * 10))
    ac_effect = room["ac_effect_dC"] if state["airConditionerState"] == 1 else 0
    val = (
        int(round(TEMP_BASE_C * 10))
        + int(round(external_delta * room["temp_sensitivity"]))
        + room["temp_bias_dC"]
        + ac_effect
        + random.randint(-8, 8)
    )
    return max(0, val)


def _room_humidity_dP(room: dict) -> int:
    external_delta = _external_humidity_dP() - int(round(HUMIDITY_BASE_P * 10))
    val = (
        int(round(HUMIDITY_BASE_P * 10))
        + int(round(external_delta * room["hum_sensitivity"]))
        + room["hum_bias_dP"]
        + random.randint(-15, 15)
    )
    return max(0, min(1000, val))


def _room_occupied_truthvalue(room: dict) -> int:
    hour = time.localtime().tm_hour
    prob = 0.6 if 7 <= hour <= 23 else 0.2
    return 1 if random.random() < prob else 2  # 1=true, 2=false


def _maybe_apply_automatic_control(state: dict) -> None:
    now = time.time()
    if now - state.get("_lastControlCheck", 0.0) < CONTROL_CHECK_SECONDS:
        return
    state["_lastControlCheck"] = now

    temp = _external_temp_dC()
    humidity = _external_humidity_dP()
    changed = False

    if temp >= state["setTempMax"] and state["airConditionerState"] == 0:
        state["airConditionerState"] = 1
        state["airConditionerActivationCount"] = (
            state["airConditionerActivationCount"] + 1
        ) & 0xFFFFFFFF
        changed = True
    elif temp <= state["setTempMin"] and state["airConditionerState"] == 1:
        state["airConditionerState"] = 0
        changed = True

    if humidity <= state["setHumidityMin"] and state["humidifierState"] == 0:
        state["humidifierState"] = 1
        state["humidifierActivationCount"] = (
            state["humidifierActivationCount"] + 1
        ) & 0xFFFFFFFF
        changed = True
    elif humidity >= state["setHumidityMax"] and state["humidifierState"] == 1:
        state["humidifierState"] = 0
        changed = True

    if changed:
        save_state(state)


def _local_ipv4() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("10.255.255.255", 1))
            ip = s.getsockname()[0]
        finally:
            s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def _update_fault(state: dict) -> None:
    """Reavalia o estado de falha a cada ~30s; estavel durante walks curtos."""
    now = time.time()
    if now - state.get("_lastFaultCheck", 0) < 30:
        return
    state["_lastFaultCheck"] = now
    if random.random() < 0.05:
        state["sensorFailureAlarm"] = 1
        state["lastAlarmDescription"] = random.choice([
            "Sensor de temperatura externo nao responde",
            "Leitura de umidade fora do intervalo plausivel",
            "Falha de comunicacao com sensor do comodo 2",
            "Sensor de presenca da Cozinha intermitente",
        ])
    else:
        state["sensorFailureAlarm"] = 2
    save_state(state)


# ============================================================
# Setters para objetos read-write
# ============================================================

def _set_enum_with_counter(state, key, raw_value, valid, counter_key):
    try:
        v = int(raw_value)
    except (TypeError, ValueError):
        return "wrong-type"
    if v not in valid:
        return "wrong-value"
    prev = state[key]
    state[key] = v
    if prev == 0 and v == 1:
        state[counter_key] = (state[counter_key] + 1) & 0xFFFFFFFF
    save_state(state)
    return "DONE"


def _set_int_in_range(state, key, raw_value, lo, hi):
    try:
        v = int(raw_value)
    except (TypeError, ValueError):
        return "wrong-type"
    if not (lo <= v <= hi):
        return "wrong-value"
    state[key] = v
    save_state(state)
    return "DONE"


def _set_string(state, key, raw_value, max_len):
    s = str(raw_value)
    if len(s) >= 2 and s.startswith('"') and s.endswith('"'):
        s = s[1:-1]
    if len(s) > max_len:
        return "wrong-value"
    state[key] = s
    save_state(state)
    return "DONE"


# ============================================================
# Tabela de OIDs servidos
# ============================================================

def build_oid_table(state: dict):
    """Lista ordenada de (oid_tuple, oid_str, snmp_type, getter, setter|None).

    Ordenacao numerica por componente (semantica SNMP lexicografica).
    """
    entries = []

    def _read_air_conditioner_state():
        _maybe_apply_automatic_control(state)
        return state["airConditionerState"]

    def _read_humidifier_state():
        _maybe_apply_automatic_control(state)
        return state["humidifierState"]

    def _read_air_conditioner_count():
        _maybe_apply_automatic_control(state)
        return state["airConditionerActivationCount"]

    def _read_humidifier_count():
        _maybe_apply_automatic_control(state)
        return state["humidifierActivationCount"]

    def _read_room_temp(room):
        _maybe_apply_automatic_control(state)
        return _room_temp_dC(room, state)

    # --- Performance group (.1.x) ---
    entries.append((OID_BASE + ".1.1.0", "gauge",
                    _external_temp_dC, None))
    entries.append((OID_BASE + ".1.2.0", "gauge",
                    _external_humidity_dP, None))
    entries.append((OID_BASE + ".1.3.0", "timeticks",
                    lambda: int((time.time() - state["startTime"]) * 100), None))

    # roomTable: colunas 1..5, indices em ROOMS. Ordem column-major.
    room_cols = [
        ("integer", lambda room: lambda: room["index"]),
        ("string",  lambda room: lambda: room["name"]),
        ("gauge",   lambda room: lambda: _read_room_temp(room)),
        ("gauge",   lambda room: lambda: _room_humidity_dP(room)),
        ("integer", lambda room: lambda: _room_occupied_truthvalue(room)),
    ]
    for col_idx, (snmp_type, factory) in enumerate(room_cols, start=1):
        for room in ROOMS:
            oid = f"{OID_BASE}.1.4.1.{col_idx}.{room['index']}"
            entries.append((oid, snmp_type, factory(room), None))

    # --- Configuration group (.2.x) ---
    entries.append((
        OID_BASE + ".2.1.0", "integer",
        _read_air_conditioner_state,
        lambda v: _set_enum_with_counter(
            state, "airConditionerState", v, {0, 1}, "airConditionerActivationCount"),
    ))
    entries.append((
        OID_BASE + ".2.2.0", "integer",
        _read_humidifier_state,
        lambda v: _set_enum_with_counter(
            state, "humidifierState", v, {0, 1}, "humidifierActivationCount"),
    ))
    for sub, key in [(3, "setTempMax"), (4, "setTempMin"),
                     (5, "setHumidityMax"), (6, "setHumidityMin")]:
        entries.append((
            OID_BASE + f".2.{sub}.0", "integer",
            (lambda k=key: state[k]),
            (lambda v, k=key: _set_int_in_range(state, k, v, lo=-1000, hi=2000)),
        ))
    entries.append((
        OID_BASE + ".2.7.0", "string",
        lambda: state["deviceName"],
        lambda v: _set_string(state, "deviceName", v, max_len=64),
    ))
    entries.append((OID_BASE + ".2.8.0", "ipaddress", _local_ipv4, None))

    # --- Accounting group (.3.x) ---
    entries.append((OID_BASE + ".3.1.0", "counter",
                    _read_air_conditioner_count, None))
    entries.append((OID_BASE + ".3.2.0", "counter",
                    _read_humidifier_count, None))

    # --- Fault group (.4.x) ---
    def _fault_flag():
        _update_fault(state)
        return state["sensorFailureAlarm"]

    def _fault_msg():
        _update_fault(state)
        return state["lastAlarmDescription"]

    entries.append((OID_BASE + ".4.1.0", "integer", _fault_flag, None))
    entries.append((OID_BASE + ".4.2.0", "string",  _fault_msg, None))

    table = []
    for oid_str, snmp_type, getter, setter in entries:
        tpl = tuple(int(p) for p in oid_str.strip(".").split("."))
        table.append((tpl, oid_str, snmp_type, getter, setter))
    table.sort(key=lambda x: x[0])
    return table


# ============================================================
# Operacoes SNMP
# ============================================================

def _oid_tuple(oid_str: str):
    return tuple(int(p) for p in oid_str.strip(".").split("."))


def handle_get(oid_str: str, table):
    target = _oid_tuple(oid_str)
    for tpl, oid, snmp_type, getter, _ in table:
        if tpl == target:
            return (oid, snmp_type, getter())
    return None


def handle_getnext(oid_str: str, table):
    target = _oid_tuple(oid_str)
    for tpl, oid, snmp_type, getter, _ in table:
        if tpl > target:
            return (oid, snmp_type, getter())
    return None


def handle_set(oid_str: str, raw_value, table) -> str:
    target = _oid_tuple(oid_str)
    for tpl, _, _, _, setter in table:
        if tpl == target:
            if setter is None:
                return "not-writable"
            return setter(raw_value)
    return "not-writable"


# ============================================================
# Modo pass_persist (loop stdin/stdout)
# ============================================================

def _emit_value(result):
    oid, snmp_type, value = result
    sys.stdout.write(f"{oid}\n{snmp_type}\n{value}\n")
    sys.stdout.flush()


def pass_persist_loop():
    state = load_state()
    table = build_oid_table(state)
    log.info("agente iniciado; %d OIDs servidos", len(table))

    while True:
        try:
            line = sys.stdin.readline()
        except (KeyboardInterrupt, EOFError):
            break
        if not line:
            break
        cmd = line.strip()
        if not cmd:
            continue
        log.debug("CMD %r", cmd)

        if cmd.upper() == "PING":
            sys.stdout.write("PONG\n")
            sys.stdout.flush()
            continue

        op = cmd.lower()
        if op in ("get", "getnext"):
            oid = sys.stdin.readline().strip()
            result = handle_get(oid, table) if op == "get" else handle_getnext(oid, table)
            if result is None:
                sys.stdout.write("NONE\n")
                sys.stdout.flush()
            else:
                _emit_value(result)
        elif op == "set":
            oid = sys.stdin.readline().strip()
            type_value = sys.stdin.readline().strip()
            parts = type_value.split(None, 1)
            value = parts[1] if len(parts) > 1 else ""
            result = handle_set(oid, value, table)
            sys.stdout.write(f"{result}\n")
            sys.stdout.flush()
        else:
            log.warning("comando desconhecido: %r", cmd)
            sys.stdout.write("NONE\n")
            sys.stdout.flush()


# ============================================================
# Modo CLI (debug e compat com snmpd "pass")
# ============================================================

def cli_mode(argv) -> int:
    state = load_state()
    table = build_oid_table(state)
    op = argv[1]
    if op == "-g" and len(argv) >= 3:
        result = handle_get(argv[2], table)
    elif op == "-n" and len(argv) >= 3:
        result = handle_getnext(argv[2], table)
    elif op == "-s" and len(argv) >= 5:
        ret = handle_set(argv[2], argv[4], table)
        if ret != "DONE":
            print(ret)
            return 1
        result = handle_get(argv[2], table)
    else:
        print("uso: agente.py -g|-n <OID> | -s <OID> <tipo> <valor>", file=sys.stderr)
        return 1
    if result is None:
        return 1
    oid, snmp_type, value = result
    print(oid)
    print(snmp_type)
    print(value)
    return 0


def main():
    if len(sys.argv) == 1:
        pass_persist_loop()
    else:
        sys.exit(cli_mode(sys.argv))


if __name__ == "__main__":
    main()
