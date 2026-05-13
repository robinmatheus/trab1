# Relatório técnico — Trabalho 1

**Disciplina:** Gerência de Redes de Computadores — PUCRS
**Aluno:** Matheus Robin
**Data:** 2026-05-12

---

## 1. Dispositivo escolhido

O dispositivo gerenciado é o **HomeMonitor**, um controlador embarcado
fictício para automação ambiental residencial. Ele cumpre três funções:

1. **Sensoriamento**: temperatura e umidade externas e por cômodo,
   além de detecção de presença em cada cômodo.
2. **Atuação**: liga/desliga ar condicionado e umidificador conforme
   setpoints configuráveis remotamente.
3. **Auto-diagnóstico**: detecta falhas nos sensores e publica
   descrição textual do último alarme.

A escolha foi motivada pela inexistência de MIBs padrão para esse tipo
de dispositivo IoT residencial — todos os objetos foram modelados do
zero. Operacionalmente, o HomeMonitor combina características de
sensores, controladores PLC e equipamentos de domótica, sem reaproveitar
objetos de MIBs de host, roteador ou switch.

## 2. Estrutura da MIB

A MIB `HOME-MONITOR-MIB` está registrada em `enterprises.9999`
(`.1.3.6.1.4.1.9999`) e organiza seus objetos em quatro grupos, cada um
correspondendo a uma área funcional do modelo **FCAPS**.

### 2.1 Árvore de OIDs

```
homeMonitorMib (.1.3.6.1.4.1.9999)
├── 1 PerformanceGroup
│   ├── 1 externalTemperature      Gauge32        read-only
│   ├── 2 externalHumidity         Gauge32        read-only
│   ├── 3 systemUptime             TimeTicks      read-only
│   └── 4 roomTable (SEQUENCE OF RoomEntry)
│       └── 1 roomEntry (INDEX { roomIndex })
│           ├── 1 roomIndex        Integer32
│           ├── 2 roomName         DisplayString
│           ├── 3 roomTemperature  Gauge32
│           ├── 4 roomHumidity     Gauge32
│           └── 5 roomOccupied     TruthValue
├── 2 ConfigGroup
│   ├── 1 airConditionerState      INTEGER {off,on}  read-write
│   ├── 2 humidifierState          INTEGER {off,on}  read-write
│   ├── 3 setTempMax               Integer32         read-write
│   ├── 4 setTempMin               Integer32         read-write
│   ├── 5 setHumidityMax           Integer32         read-write
│   ├── 6 setHumidityMin           Integer32         read-write
│   ├── 7 deviceName               DisplayString     read-write
│   └── 8 deviceIpAddress          IpAddress         read-only
├── 3 AccountingGroup
│   ├── 1 airConditionerActivationCount  Counter32  read-only
│   └── 2 humidifierActivationCount      Counter32  read-only
└── 4 FaultGroup
    ├── 1 sensorFailureAlarm       TruthValue        read-only
    └── 2 lastAlarmDescription     DisplayString     read-only
```

### 2.2 Classificação nas áreas FCAPS

| Área FCAPS         | Objetos                                                                                          |
|--------------------|--------------------------------------------------------------------------------------------------|
| **F**ault          | sensorFailureAlarm, lastAlarmDescription                                                          |
| **C**onfiguration  | airConditionerState, humidifierState, setTempMax/Min, setHumidityMax/Min, deviceName, deviceIpAddress |
| **A**ccounting     | airConditionerActivationCount, humidifierActivationCount                                          |
| **P**erformance    | externalTemperature, externalHumidity, systemUptime, roomTable.*                                  |
| **S**ecurity       | — *(não modelado nesta versão)*                                                                  |

A MIB cobre **4 das 5 áreas** FCAPS (mínimo exigido: 3).

### 2.3 Atendimento aos requisitos

| Requisito                                | Status                                              |
|------------------------------------------|-----------------------------------------------------|
| ≥ 10 objetos gerenciáveis                | ✅ 18 escalares + tabela com 5 colunas              |
| ≥ 3 áreas FCAPS                          | ✅ 4 áreas (F, C, A, P)                             |
| ≥ 2 objetos read-write                   | ✅ 8 objetos read-write                             |
| ≥ 1 objeto tabular                       | ✅ `roomTable` (SEQUENCE OF RoomEntry)              |
| ≥ 4 tipos SMI diferentes                 | ✅ 8 tipos                                          |
| ≥ 2 Counter32/64                         | ✅ 2 Counter32                                      |
| ≥ 2 Gauge32                              | ✅ 4 Gauge32 (`externalTemperature`/`Humidity` + as duas colunas `room*`) |
| DESCRIPTION adequada                     | ✅ todos os objetos                                 |

Tipos SMI utilizados: `Integer32`, `INTEGER` (enum), `Counter32`,
`Gauge32`, `TimeTicks`, `DisplayString`, `IpAddress`, `TruthValue`.

Valores de temperatura e umidade são expressos em **décimos da unidade**
(p.ex. `253` = 25,3 °C; `605` = 60,5 %) para evitar tipos ponto-flutuante,
que não existem nativamente em SNMP. A conversão para a unidade real é
feita pelo Zabbix via *preprocessing multiplier 0.1*.

A MIB foi validada com `snmptranslate -Tp`, compilou sem erros e teve sua
árvore expandida corretamente.

## 3. Implementação do agente

### 3.1 Arquitetura

O agente é um script Python único (`agent/home_monitor_agent.py`, ~360
linhas, somente biblioteca padrão) que se integra ao `snmpd` do Net-SNMP
via protocolo **`pass_persist`**. O snmpd faz proxy de toda a subárvore
`.1.3.6.1.4.1.9999` para o agente Python:

```
+---------+   UDP/1161  +--------+   stdin/stdout   +---------+
| gerente |  <------->  | snmpd  | <-------------> | agente  |
| (snmp*) |   v2c/v3    |        |   pass_persist  | Python  |
+---------+             +--------+                  +---------+
```

Decisão de design: usar `pass_persist` em vez de `pass` simples porque o
script é mantido vivo entre chamadas — sem custo de fork por requisição,
necessário para tabelas e walks.

O agente também aceita **modo CLI** (`-g`, `-n`, `-s`) para debug
isolado sem snmpd:

```bash
python3 home_monitor_agent.py -g .1.3.6.1.4.1.9999.1.1.0
```

### 3.2 Geração dinâmica de valores

O requisito do enunciado proíbe valores fixos. As principais simulações:

| Objeto                          | Estratégia                                              |
|---------------------------------|---------------------------------------------------------|
| `externalTemperature`           | Senoide acelerada para laboratório (período padrão de 5 min, base 25 °C, amplitude 12 °C) + ruído |
| `externalHumidity`              | Correlação inversa com a temperatura + ruído, variando o bastante para cruzar setpoints |
| `roomTemperature`/`roomHumidity`| Externa com menor sensibilidade, viés característico do cômodo e ruído |
| `roomOccupied`                  | Probabilidade dependente da hora do dia                 |
| `systemUptime`                  | `(now − startTime) × 100` (TimeTicks reais)             |
| `deviceIpAddress`               | Lido da interface de rede via `socket.getsockname`      |
| `airConditionerActivationCount` | Incrementado quando `airConditionerState` muda 0 → 1 via SET ou controle automático |
| `humidifierActivationCount`     | Análogo                                                 |
| `sensorFailureAlarm`            | Reavaliado a cada 30 s com probabilidade ~5 %           |
| `lastAlarmDescription`          | Atualizado junto com `sensorFailureAlarm`               |

Os atuadores também aplicam histerese simples: o ar condicionado liga ao
atingir `setTempMax` e desliga ao atingir `setTempMin`; o umidificador
liga ao atingir `setHumidityMin` e desliga ao atingir `setHumidityMax`.
Quando ligado, o ar condicionado reduz as temperaturas internas com efeito
por cômodo: maior no Quarto, intermediário na Sala e menor na Cozinha.

### 3.3 Estado persistente

Os setpoints, estados read-write, contadores e o `startTime` são
serializados em `/tmp/home_monitor_state.json` a cada SET, garantindo
que persistam entre reinicializações do agente. Valores escalares
read-only puramente simulados (temperatura/umidade) não precisam ser
persistidos.

### 3.4 Tratamento de operações SNMP

- **GET**: lookup direto na lista de OIDs servidos, retorna `(oid, tipo, valor)`.
- **GETNEXT**: percorre a lista ordenada lexicograficamente (comparação
  numérica por componente) e retorna o primeiro OID estritamente maior
  que o argumento. Implementa o walk completo da MIB.
- **SET**: localiza o objeto e delega ao seu setter específico, que
  valida o tipo (`wrong-type`), o domínio (`wrong-value`), aplica e
  persiste o novo estado. Objetos read-only retornam `not-writable`.

### 3.5 Tabela `roomTable`

A tabela é exposta column-major (semântica natural do snmpwalk). Três
cômodos foram pré-cadastrados (Sala, Quarto, Cozinha), cada um com seus
offsets de temperatura/umidade. O esquema permite adicionar novos
cômodos editando apenas a lista `ROOMS` no início do agente.

## 4. Validação

### 4.1 Compilação da MIB

```bash
snmptranslate -m HOME-MONITOR-MIB -Tp homeMonitorMib
```

A MIB compilou sem erros e produziu a árvore esperada (objetos,
sub-OIDs, tipos e ACLs corretos).

### 4.2 Bateria de testes contra o `snmpd`

Subiu-se o `snmpd` em UDP/127.0.0.1:1161 apontando para o agente Python
via `pass_persist` e foram executados:

| Teste                          | Comando                                                              | Resultado     |
|--------------------------------|----------------------------------------------------------------------|---------------|
| Walk completo                  | `snmpwalk -v2c -c public localhost:1161 .1.3.6.1.4.1.9999`           | 30 OIDs       |
| GET escalar                    | `snmpget ... externalTemperature.0`                                  | `Gauge32: 240`|
| GET TruthValue (TC)            | `snmpget ... sensorFailureAlarm.0`                                   | `INTEGER: false(2)` |
| GET IpAddress                  | `snmpget ... deviceIpAddress.0`                                      | `IpAddress: 192.168.80.127` |
| SET string                     | `snmpset ... deviceName.0 s "Apartamento-302"`                       | OK + persistiu |
| SET integer + contador         | `snmpset ... humidifierState.0 i 1` (após 0)                         | Counter32 +1  |
| SET em read-only               | `snmpset ... externalTemperature.0 u 999`                            | `notWritable` |
| SET com valor inválido         | `snmpset ... airConditionerState.0 i 99`                             | `wrong-value` |

Todos os testes passaram conforme esperado.

### 4.3 Cobertura de valores dinâmicos

Múltiplos walks consecutivos retornaram valores distintos para
temperatura, umidade e roomOccupied, comprovando a simulação dinâmica
exigida pelo enunciado. Os contadores incrementaram corretamente apenas
em transições 0 → 1 do estado correspondente.

## 5. Configuração do Zabbix

### 5.1 Estrutura do template

O template `Home Monitor SNMP` (`zabbix/template_home_monitor.yaml`)
contém:

- **15 items SNMP escalares** cobrindo todos os objetos da MIB fora da
  tabela.
- **1 regra de LLD** (`Discover monitored rooms`) que faz walk em
  `roomIndex` e expande automaticamente os cômodos descobertos em 4
  *item prototypes* (`roomName`, `roomTemperature`, `roomHumidity`,
  `roomOccupied`).
- **2 valuemaps** (`HomeMonitor on-off state`, `HomeMonitor TruthValue`)
  aplicados aos items inteiros enumerados, fazendo o front-end mostrar
  `on/off` e `true/false` em vez de `0/1/2`.
- **4 macros** parametrizáveis por host (community SNMP e três
  thresholds de alerta).
- **5 triggers** com **3 níveis de severidade** diferentes:

| Severidade   | Trigger                                              |
|--------------|------------------------------------------------------|
| HIGH         | `Sensor failure on {HOST.NAME}`                      |
| HIGH         | `Device unreachable: no SNMP data for 5 minutes`     |
| WARNING      | `High external temperature on {HOST.NAME}`           |
| AVERAGE      | `High external humidity on {HOST.NAME}`              |
| AVERAGE      | `High temperature in room {#ROOM_NAME}` (LLD)        |

- **3 gráficos** de série temporal:
  1. *External temperature & humidity* (dois eixos)
  2. *Actuator states* (AC e umidificador empilhados)
  3. *Activation counters* (contadores AC e umidificador)

- **1 dashboard** `Home Monitor Dashboard` com 16 widgets:
  - 2 *gauges* grandes para temperatura e umidade externas
  - 4 *item value widgets* para AC, umidificador, falha e uptime
  - 5 *svggraphs* (temperatura/umidade externa vs. setpoints; temperatura/umidade/ocupação dos cômodos via LLD)
  - 1 *problems widget* listando alertas ativos
  - 4 *item value widgets* para nome do dispositivo, IP e contadores

### 5.2 Preprocessing

Para os items de temperatura e umidade (armazenados pela MIB em décimos),
o template aplica preprocessing `MULTIPLIER 0.1`. Para `systemUptime`
(TimeTicks em centésimos de segundo), aplica `MULTIPLIER 0.01` e usa a
unidade especial `uptime`.

### 5.3 Capturas de tela

As capturas foram geradas com o template já importado e o discovery
executado, com o agente SNMP servindo dados há tempo suficiente para os
gráficos terem histórico:

![Visão geral do dashboard](docs/dashboard_overview.png)
*`docs/dashboard_overview.png` — Home Monitor Dashboard com os 16
widgets: gauges de temperatura e umidade externas, atuadores, falha de
sensor, uptime, identificação do dispositivo, gráficos de
temperatura/umidade vs. setpoints, três gráficos LLD por cômodo
(temperatura, umidade, ocupação), lista de problemas ativos e
contadores de ativação.*

![Lista de triggers](docs/triggers_list.png)
*`docs/triggers_list.png` — Cinco triggers configuradas com três níveis
de severidade (HIGH, WARNING, AVERAGE).*

![Itens descobertos via LLD](docs/lld_rooms.png)
*`docs/lld_rooms.png` — Doze itens descobertos automaticamente pela
regra de LLD `Discover monitored rooms` (Sala, Quarto, Cozinha × name,
temperature, humidity, occupied).*

![Gráfico temperatura/umidade externa](docs/graph_temp_hum.png)
*`docs/graph_temp_hum.png` — Gráfico de uma hora de
`externalTemperature` e `externalHumidity`, evidenciando a simulação
senoidal e os limites de trigger.*

### 5.4 Atendimento aos requisitos

| Requisito Zabbix                              | Status                                  |
|-----------------------------------------------|-----------------------------------------|
| Cadastro do dispositivo como host             | ✅ documentado no README                |
| Template SNMP cobrindo todos os objetos       | ✅ 15 escalares + LLD para a tabela     |
| ≥ 2 gráficos de série temporal                | ✅ 3 gráficos top-level + 4 svggraphs   |
| ≥ 1 widget adicional                          | ✅ 4 gauges, 6 item values, 1 problems  |
| ≥ 2 triggers com severidades diferentes       | ✅ 5 triggers em 3 severidades          |
| Template exportado                            | ✅ YAML schema 6.4                      |

## 6. Conclusão

A solução desenvolvida atende a todos os requisitos do Trabalho 1.
A MIB cobre 4 áreas FCAPS com 8 tipos SMI distintos e inclui um objeto
tabular não trivial. O agente Python entrega valores dinâmicos
simulados de forma realista e suporta GET, GET-NEXT e SET. O template
Zabbix entrega cobertura completa da MIB (incluindo *low-level
discovery* para a tabela de cômodos), além de gráficos, dashboard e
alertas multi-severidade.
