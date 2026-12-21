# Usage Queries

Prometheus queries voor het berekenen van geheugengebruik en kosten op ODCN, in de vorm waarin ODCN factureert.

## Uitvoeren

- Voer de queries uit in de **billing tenant** (datasource `mimir-billing`)
- Voer ze uit als **Instant query**, niet als Range query

## Bestanden

- `memory-usage-fixed-range.promql`: vaste periode van 31 dagen tot het evaluatiemoment. Pas `[31d:10m]` aan voor andere periodes.
- `memory-usage-grafana-range.promql`: gebruikt Grafana's time picker (`$__range`). Selecteer de gewenste maand in de time picker (bijv. 2026-01-01 tot 2026-02-01), of "This month so far" voor de lopende maand.

## Queries per paneel

Elk bestand bevat drie queries die als aparte queries in hetzelfde Grafana paneel gebruikt worden:

- **Query A**: geheugengebruik van de tenants `rig-prd` en `rig-staging` in GiB, als request plus het gebruik boven de request
- **Query B**: hetzelfde in EUR (prijs per GiB: 27 EUR)
- **Query C**: geheugengebruik en kosten van de system tenant `rig-system`. ODCN rekent die namespace alleen op gebruik, niet op de request.

Het factuurbedrag is Query A plus Query C. De factuur noemt de eenheid "GB", maar rekent in GiB.

## Verschillen met de query van ODCN

- **Sampling**: ODCN neemt een sample per 30 seconden, deze queries per 10 minuten. Dat is lichter en wijkt bij ons gebruik weinig af.
- **Lopende maand**: de query deelt door het gekozen tijdbereik. Kies voor een lopende maand "This month so far" (`now/M` tot `now`), dan toont hij het verwachte maandgemiddelde op basis van het gebruik tot nu toe. Met de hele maand als bereik zie je alleen het opgebouwde deel. Ontbrekende samples tellen als nul, net als op de factuur; `avg_over_time` zou ze overslaan en een afgesloten maand te hoog geven.
- **`container=""`**: telt alleen het totaal per pod. Zonder dit filter tellen de pod en elke container los mee en komt het gebruik dubbel uit.
