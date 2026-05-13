# Trabalho 1 — Gerenciamento SNMP do dispositivo HomeMonitor

**Disciplina:** Gerência de Redes de Computadores — PUCRS
**Aluno:** Matheus Robin
**Professor:** Marcelo Veiga Neves

## Dispositivo

O **HomeMonitor** é um dispositivo embarcado fictício de monitoramento e
controle ambiental residencial. Ele integra:

- Sensores externos de temperatura e umidade.
- Sensores por cômodo (temperatura, umidade, presença).
- Atuadores: ar condicionado e umidificador, controlados via SNMP.
- Lógica de setpoints (limites máximos/mínimos) configurável remotamente.
- Detecção e reporte de falhas de sensor.

Ele expõe sua interface de gerenciamento via SNMPv2c sob a MIB
proprietária **HOME-MONITOR-MIB** (`enterprises.9999`).

## Estrutura do repositório

```
trab1/
├── mib/
│   └── HOME-MONITOR-MIB.txt         # MIB SMIv2
├── agent/
│   └── home_monitor_agent.py        # agente SNMP em Python (pass_persist)
├── snmp/
│   └── snmpd.conf                   # configuração do snmpd
├── zabbix/
│   └── template_home_monitor.yaml   # template Zabbix 7.0
├── relatorio.md                     # relatório técnico
├── t1-gerenciamento-snmp.pdf        # enunciado
└── README.md
```

## Requisitos para execução

- Linux com Net-SNMP instalado (testado em Ubuntu 24.04):
  ```bash
  sudo apt install snmp snmpd snmp-mibs-downloader
  ```
- Python 3.9+ (sem dependências externas)
- Zabbix 6.4 (versão da Atividade 7 do LabRedes) (server + frontend) para a parte de monitoramento

## Como executar

### 1. Subir o agente SNMP

O agente é um script `pass_persist` chamado pelo `snmpd`. Aponte seu
`snmpd` para o `snmpd.conf` do projeto:

```bash
snmpd -f -Lo -C -c $PWD/snmp/snmpd.conf
```

> `-f` mantém em foreground, `-Lo` envia logs para stdout, `-C` ignora os
> snmpd.conf padrão e usa apenas o passado em `-c`. A configuração do
> projeto usa UDP/1161 para rodar sem `sudo` e evitar colisão com o
> serviço `snmpd` do sistema na porta 161.

Em produção/laboratório, normalmente bastaria copiar o trecho `pass_persist`
do `snmp/snmpd.conf` para o `/etc/snmp/snmpd.conf` do sistema e reiniciar
o serviço (`sudo systemctl restart snmpd`).

### 2. Validar com ferramentas SNMP

Carregar a MIB localmente para usar nomes simbólicos:

```bash
mkdir -p ~/.snmp/mibs
cp mib/HOME-MONITOR-MIB.txt ~/.snmp/mibs/
export MIBDIRS="+/var/lib/mibs/ietf:$HOME/.snmp/mibs"
```

Walk completo:

```bash
snmpwalk -v2c -c public -m +HOME-MONITOR-MIB 127.0.0.1:1161 \
    HOME-MONITOR-MIB::homeMonitorMib
```

GET de um objeto:

```bash
snmpget -v2c -c public -m +HOME-MONITOR-MIB 127.0.0.1:1161 \
    HOME-MONITOR-MIB::externalTemperature.0
```

SET (requer a community read-write `private`):

```bash
# Ligar o ar condicionado (incrementa o contador de ativacoes)
snmpset -v2c -c private 127.0.0.1:1161 .1.3.6.1.4.1.9999.2.1.0 i 1

# Renomear o dispositivo
snmpset -v2c -c private 127.0.0.1:1161 .1.3.6.1.4.1.9999.2.7.0 s "Apartamento-302"

# Alterar o setpoint maximo de temperatura para 28,0 C (decimos)
snmpset -v2c -c private 127.0.0.1:1161 .1.3.6.1.4.1.9999.2.3.0 i 280
```

O agente também pode ser usado em **modo CLI** (sem snmpd) para debug
rápido:

```bash
python3 agent/home_monitor_agent.py -g .1.3.6.1.4.1.9999.1.1.0
python3 agent/home_monitor_agent.py -n .1.3.6.1.4.1.9999
python3 agent/home_monitor_agent.py -s .1.3.6.1.4.1.9999.2.2.0 integer 1
```

Por padrão, a simulação usa um "dia virtual" de 5 minutos. Assim a
temperatura e a umidade cruzam os setpoints durante a demonstração, e os
estados `airConditionerState` e `humidifierState` alternam automaticamente
com base em `setTempMin/setTempMax` e `setHumidityMin/setHumidityMax`.
Quando o ar condicionado está ligado, ele reduz principalmente a temperatura
do Quarto, reduz moderadamente a da Sala e tem efeito menor na Cozinha.

Para acelerar ou suavizar a simulação:

```bash
HM_SIM_DAY_SECONDS=120 HM_TEMP_AMPLITUDE_C=14 snmpd -f -Lo -C -c $PWD/snmp/snmpd.conf
```

### 3. Importar o template no Zabbix

1. Logue no Zabbix em `http://localhost/zabbix` (Admin / zabbix).
2. Acesse **Configuration → Templates** no menu lateral.
3. Clique no botão **Import** no canto superior direito.
4. Em *Import file*, selecione `zabbix/template_home_monitor.yaml`.
5. Mantenha as opções padrão de import e clique em **Import**.

Cadastre o host:

1. **Coleta de dados → Hosts → Criar host**.
2. **Nome do host**: qualquer identificador único *que não colida com o
   nome do template já importado* (ex.: `HomeMonitor-01`,
   `homemonitor.local`). O Zabbix exige que hosts e templates tenham
   nomes diferentes.
3. **Nome visível** (opcional): `Home Monitor`.
4. **Templates**: `Home Monitor SNMP`.
5. Adicione uma interface **SNMP** apontando para o IP/porta do agente:
   `127.0.0.1` porta `1161` se o Zabbix estiver no mesmo host. Se o
   Zabbix estiver em container, use o IP do host visto pelo container em
   vez de `127.0.0.1`.
6. Salve e aguarde alguns minutos para a coleta começar e o LLD descobrir
   os cômodos.

Se os widgets de `Device name`, `Device IP` ou dos cômodos ficarem vazios
logo após a importação, reimporte o template marcando atualização de itens
existentes e execute manualmente:

- **Data collection → Hosts → HomeMonitor → Discovery rules → Discover monitored rooms → Execute now**.
- **Items → Device name / Device IP address → Execute now**.

Os cômodos só aparecem depois que a regra de descoberta cria os itens
`Room [Sala]`, `Room [Quarto]` e `Room [Cozinha]`.

Macros do host (opcionais — sobrescrevem os defaults do template):

| Macro                     | Valor padrão | Significado                          |
|---------------------------|--------------|--------------------------------------|
| `{$SNMP.COMMUNITY}`       | `public`     | Community SNMPv2c                    |
| `{$HM.TEMP.MAX.WARN}`     | `32`         | Limite (°C) para trigger WARNING    |
| `{$HM.HUM.MAX.WARN}`      | `85`         | Limite (%) para trigger AVERAGE     |
| `{$HM.ROOM.TEMP.MAX.WARN}`| `32`         | Limite por cômodo (°C)              |

O dashboard `Home Monitor Dashboard` é importado junto com o template e
pode ser aberto em **Dashboards → All dashboards → Home Monitor Dashboard**.

## Estado persistente

O agente grava o estado dos objetos `read-write` e dos contadores em
`/tmp/home_monitor_state.json`. Para reiniciar do zero, basta apagar o
arquivo. Logs do agente vão para `/tmp/home_monitor_agent.log`.
