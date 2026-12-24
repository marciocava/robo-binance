# Grafana com a fonte de dados e o painel já configurados (nada para clicar).
FROM grafana/grafana:13.3.1

COPY provisioning /etc/grafana/provisioning
# Fora de /var/lib/grafana: o volume de dados esconderia os painéis novos.
COPY dashboards /etc/grafana/dashboards
