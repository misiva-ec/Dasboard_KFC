# Juan Valdez · reporte de performance

Integra el ZIP `jv-dashboard-juan-valdez.zip` (diciembre de 2026) en MKP ONE. Incluye
resumen de campañas, comparación semanal, creatividades y registro de optimizaciones.

Las 24 consultas están fijadas en `app/data/juan_valdez_datasets.json`: el cliente
solo puede elegir las fechas del resumen y del comparativo, nunca campos,
cuentas ni URLs.
Se verificaron las 24 consultas con Windsor real el 10 de diciembre de 2026.
Meta usa `7d_click,1d_view`; `select_accounts` limita cada conector a su cuenta.
El alcance se consulta por periodo, sin sumar los alcances diarios o semanales.

## Actualización y datos

`app.juan_valdez_entrypoint:app` incorpora el router al servicio KFC existente.
Crea únicamente las tablas aditivas `juan_valdez_report_sources` y
`juan_valdez_report_entries` y `juan_valdez_report_weekly_analysis`; reutiliza `juan_valdez_share` para conservar enlaces.
La configuración y las credenciales se leen del `.env` del servidor.

- `WINDSOR_API_KEY`: clave de servidor existente.
- `JV_META_ACCOUNT_ID`: `301009121185984`.
- `JV_TIKTOK_ACCOUNT_ID`: `7459827329586626561`.
- `JV_GOOGLE_ACCOUNT_ID`: `235-008-6978`.
- `JV_DV360_ACCOUNT_ID`: `702491183`.
- `JV_META_ATTRIBUTION_WINDOW`: `7d_click,1d_view`.
- `JV_REPORT_REFRESH_CRON`: `*/15 * * * *` (UTC).
- `JV_REPORT_CACHE_TTL_SECONDS`: `900`.
- `JV_WINDSOR_REFRESH_INTERVAL`: `15min`, permitido por la cuenta de Windsor.

Las opciones `JV_REPORT_*` son propias de este reporte y no modifican el cron
ni la caché del módulo Juan Valdez anterior.

Al iniciar se prepara el último comparativo completo de lunes a domingo según
`America/Guayaquil`. Cada 15 minutos se refrescan las fuentes en segundo plano,
con un máximo de tres consultas simultáneas. Los GET leen la base de datos y
responden sin esperar a Windsor. Elegir otras semanas prepara su corte aparte.
Los fallos conservan el último corte de esa misma consulta, se indican en el
reporte y tienen cinco minutos de espera antes de reintentar. Un resultado vacío
válido se distingue de una fuente pendiente o fallida. No hay cifras simuladas.
Un rango histórico que antes tenía filas no se sustituye por una respuesta vacía.
Las cuatro fuentes diarias conservan además la cobertura por campaña y día de
los datos anteriores a la ventana reciente de tres días. Si Windsor la pierde,
el corte anterior y su fecha permanecen y la fuente marca un fallo visible.
El historial de actividad con ventanas móviles de 28/45 días puede caducar
legítimamente sin activar esta protección.
Cada consulta solicita `refresh_since=3d` y `refresh_interval=15min` a Windsor;
se verificaron las 24 fuentes con estos parámetros. Los datos recientes se
revalidan según la disponibilidad del conector, sin prometer entrega instantánea.

Las notas y optimizaciones se guardan en la base de datos para todo el equipo.
El enlace público permite leer; no permite refrescar manualmente ni escribir.
Los nombres y correos de quienes modificaron campañas se omiten en la respuesta
pública. Las respuestas usan `Cache-Control: no-store`.
El middleware comprime con gzip las respuestas del reporte a partir de 1 KiB;
no cambia el transporte de los otros módulos del backend.

## Historial de cambios y filtro de fechas

`optimizationChanges` contiene los cambios comprobados de todo el historial
actualmente disponible, independiente de las fechas del comparativo. Entrega
`defaultStart` y `defaultEnd` para la última semana completa de lunes a domingo
en `America/Guayaquil`, `availableFrom` y `availableTo` para los límites del filtro,
`records` con las acciones y `coverage` con la ventana de cada plataforma.
El frontend filtra ese mismo corte sin volver a consultar Windsor por cada fecha.

Los cambios iguales del mismo día, campaña, plataforma y acción se agrupan,
conservando su cantidad. Los registros manuales anteriores también se conservan.
El límite inicial incluye el registro más antiguo disponible y las ventanas de
las fuentes; no acredita cobertura completa para todas las plataformas. Meta
entrega una ventana móvil de 45 días y Google Ads de 28 días. La cobertura de un
corte de respaldo conserva su propia fecha, sin fingir una consulta más reciente.
TikTok y DV360 no entregan su historial de cambios mediante este conector.

La respuesta contiene acciones y detalles registrados: presupuestos, estados,
segmentación, pujas, calendario, anuncios y registros del equipo. Los nombres y
correos de los actores se omiten. Las notas del equipo conservan su procedencia;
no se generan motivos ni conclusiones. No se ejecuta ningún análisis automático
ni se envían lecturas de modelos en las vistas privada o pública. El historial
previo de análisis se conserva en su tabla, sin consultarlo ni modificarlo.

`weeklyOptimizations` se mantiene temporalmente para documentos abiertos antes
de esta versión; contiene únicamente el subconjunto factual de la semana, sin
metadatos de análisis. Los refrescos de fuentes continúan cada quince minutos,
al iniciar y bajo demanda, y no programan consultas al modelo.

## API

Privados, con el Bearer y los roles habituales del backend KFC:

- `GET /api/juan-valdez/report`
- `GET /api/juan-valdez/report/status`
- `POST /api/juan-valdez/report/refresh` → `202`.
- `POST /api/juan-valdez/report/share`
- `DELETE /api/juan-valdez/report/share`
- `POST /api/juan-valdez/report/entries`

Públicos: `GET /api/public/juan-valdez/{token}/report` y
`GET /api/public/juan-valdez/{token}/report/status`.

`status` lee únicamente las fechas y banderas de las fuentes y la versión de
los registros del equipo. Comparte `revision` con el reporte completo sin leer
sus columnas JSON. El frontend lo consulta cada minuto (cada 10 segundos si hay
un refresco en marcha), descarga datos solo al cambiar la revisión y conserva
el último corte ante fallos de red. Los tokens revocados también invalidan `status`.

Las fechas opcionales del GET son `a_desde`, `a_hasta`, `b_desde`, `b_hasta`,
`resumen_desde` y `resumen_hasta`. Las cuatro del comparativo se envían juntas o
se omiten; las dos del resumen también se envían juntas o se omiten. La respuesta
normaliza siempre las seis en `periods`. `refresh` acepta el mismo contrato como
JSON y mantiene la compatibilidad con clientes anteriores de cuatro fechas.

El resumen predeterminado abarca del 01/10/2026 a hoy, en Ecuador. Su filtro es
independiente del comparativo semanal. Las nueve fuentes agregadas del resumen
(alcance por campaña de Meta/TikTok, cinco demografías, anuncios Meta y alcance
por anuncio TikTok) consultan exactamente el rango elegido. Nunca se suma alcance
diario. Las fuentes diarias y los historiales conservan todo el periodo de la
campaña para permitir comparaciones y conservar los registros de cambios.

Los rangos personalizados usan claves de caché distintas para esas nueve fuentes;
un alcance del acumulado nunca se utiliza como respaldo de un rango diferente.
Si falta el corte elegido se devuelve pendiente y se prepara en segundo plano.
Los cortes se refrescan al vencer su TTL mediante el sondeo normal. El rango
predeterminado reutiliza las firmas móviles existentes y el cron sigue preparando
24 fuentes cada quince minutos.
Los registros reciben `{kind: "notes"|"optimizations", payload: {...}}`.
Las consultas de fechas inválidas se rechazan y los enlaces revocados dan 404.

## Despliegue

Los cambios de este reporte en `main` ejecutan
`.github/workflows/deploy-juan-valdez.yml`: pruebas en Python 3.11, subida SSH
y despliegue con `docker-compose.juan-valdez.yml`. Los secretos SSH son
`DEPLOY_SSH_HOST`, `DEPLOY_SSH_PORT`, `DEPLOY_SSH_USER`, `DEPLOY_SSH_PASSWORD`.
Windsor y la base de datos conservan sus credenciales en el servidor.

`scripts/deploy-juan-valdez.sh` sube exclusivamente los archivos del reporte;
preserva los módulos KFC adicionales de producción, `.env` y la base de datos.
Construye la imagen antes de sustituir el contenedor, verifica `/health` y el
401 del endpoint privado y revierte a la imagen anterior si falla.

Manualmente, desde el directorio del backend en el servidor:

```sh
docker compose -f docker-compose.yml -f docker-compose.juan-valdez.yml up -d --build --no-deps api
```

Validación: `pytest tests/test_juan_valdez_report.py tests/test_juan_valdez_report_analysis.py -q`. No consulta Windsor.
