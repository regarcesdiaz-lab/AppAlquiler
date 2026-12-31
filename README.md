# AlquilerApp (nombre provisional)

SaaS para propietarios de apartamentos en República Dominicana que automatiza el cobro de alquileres.
Contexto completo, reglas y alcance: [CLAUDE.md](CLAUDE.md). Marca: [docs/BRAND.md](docs/BRAND.md).

## Estructura

```
backend/   API FastAPI + Alembic + agentes + worker RQ (Python 3.12, corre en Docker)
mobile/    App del propietario: iOS, Android y panel web (Expo + Expo Router, TypeScript)
web/       Sitio público (Next.js, exportación estática)
infra/     Scripts de inicialización de Postgres para docker-compose
scripts/   test-backend-docker.ps1, test-web-e2e-docker.ps1, gen-api.ps1
docs/      Guía de marca
```

## Requisitos

- Windows 10/11 con PowerShell
- Docker Desktop, Node 24 (npm 11), Git
- En el teléfono: **Expo Go** (App Store / Google Play)

No hace falta Python en Windows: **el backend se ejecuta y se prueba siempre en Docker** (Smart App Control bloquea los módulos compilados de Python fuera de Docker; ver "Problemas conocidos").

Recomendado: trabajar fuera de OneDrive (p. ej. `C:\dev\alquilerapp`), porque la sincronización de `node_modules` rompe instalaciones.

## 1. Backend (Docker)

```powershell
cd C:\dev\alquilerapp
docker compose up -d
```

Levanta cuatro servicios:

| Servicio | Qué es | Puerto |
|---|---|---|
| `postgres` | PostgreSQL 16, con las bases `alquilerapp` y `alquilerapp_test` | 5432 |
| `redis` | Redis 7 | 6379 |
| `api` | FastAPI con recarga automática | 8000 |
| `worker` | Worker de RQ (tareas en segundo plano), se reinicia solo al cambiar el código | — |

- Salud: <http://localhost:8000/health> → `{"status":"ok","database":"ok","redis":"ok",...}`
- Documentación interactiva: <http://localhost:8000/docs>
- El código de `backend/` está montado dentro de los contenedores: guardas un archivo y la API se recarga en un par de segundos.
- Las dependencias salen de `backend/uv.lock` (versiones exactas, las mismas que usa CI).
- Configuración opcional: copia `backend/.env.example` a `backend/.env`. Las URLs de base de datos y Redis las pone `docker-compose.yml`; no hace falta tocarlas.
- Para cambiar usuario o clave de Postgres, copia `.env.example` a `.env` en la raíz **antes** del primer arranque.
- `MESSAGING_MODE=simulator` (por defecto) garantiza que no salga ningún mensaje real.

### Comandos del día a día

```powershell
# Levantar y apagar
docker compose up -d                 # levanta todo en segundo plano
docker compose ps                    # estado de los servicios
docker compose down                  # apaga todo (los datos de Postgres se conservan)

# Logs
docker compose logs -f api           # logs de la API en vivo (Ctrl+C para salir)
docker compose logs -f worker        # logs del worker
docker compose logs --tail 100 api   # las últimas 100 líneas

# Tests del backend (ruff + formato + pytest, igual que CI)
.\scripts\test-backend-docker.ps1
.\scripts\test-backend-docker.ps1 -k health          # solo pytest, con estos argumentos
.\scripts\test-backend-docker.ps1 tests/test_jobs.py -x

# Migraciones (Alembic)
docker compose exec api alembic upgrade head                           # aplicar
docker compose exec api alembic revision --autogenerate -m "mensaje"   # crear una nueva
docker compose exec api alembic downgrade -1                           # deshacer la última

# Datos demo (1 organización; 2 residenciales de apartamentos, 1 de casas y 1 casa individual;
# 8 inquilinos: al día, pago parcial, fecha acordada para hoy, contrato por terminar, atrasado y
# uno con balance anterior; 1 inquilino anterior, un pago anulado y archivos reales)
# Entrar con carmen.demo@example.com / demo-alquiler-2026 (solo desarrollo)
docker compose exec api python -m scripts.seed_demo           # crearlos
docker compose exec api python -m scripts.seed_demo --reset   # borrarlos y volver a crearlos

# Cliente TypeScript de la API (después de cambiar endpoints o esquemas)
.\scripts\gen-api.ps1

# Otros
docker compose exec api ruff format .        # formatear el código
docker compose exec api python               # consola de Python dentro del contenedor
docker compose restart api worker            # reiniciar a mano
```

Los tests usan la base `alquilerapp_test`: la crean si no existe, aplican las migraciones y deshacen cada test con un rollback. Se niegan a correr si `TEST_DATABASE_URL` es igual a `DATABASE_URL`.

### API del propietario (`/v1`)

Documentación interactiva en <http://localhost:8000/docs> (desactivada con `APP_ENV=production`). Para probarla: "Authorize" no hace falta; usa `POST /v1/auth/login` con `client: "app"` y pega el `access_token` como Bearer.

| Cliente | Cómo se autentica |
|---|---|
| App móvil | `Authorization: Bearer <access_token>` (JWT, 15 min) + `refresh_token` opaco (60 días, rota en cada uso; reutilizar uno viejo cierra esa sesión) |
| Panel web | Cookie `httpOnly` de sesión (7 días sin uso, 30 días máximo) + header `X-CSRF-Token` en todo POST/PUT/PATCH/DELETE. El token CSRF llega en el login y en `GET /v1/auth/session`; se guarda solo en memoria |

- Contraseñas con Argon2id. Enlace mágico por correo (15 min, un solo uso). Límites de intentos en Redis (`429` con `Retry-After`).
- En desarrollo el correo sale en el log de la API (`docker compose logs -f api`): ahí aparece el enlace mágico. WhatsApp usa el simulador (ver abajo).
- CORS permite el origen del panel (`CORS_ORIGINS`, por defecto `http://localhost:8081`) y, si está encendido, el del portal del inquilino (`PORTAL_URL`). La sesión por cookie del dueño solo se acepta desde el panel, también para leer.
- Variables nuevas en `backend/.env.example`: `SECRET_KEY` (obligatoria en producción, 32+ caracteres), `PANEL_URL`, duración de tokens y sesiones, `COOKIE_SECURE`.
- Todo recurso de otra organización responde 404. `tests/test_isolation_api.py` recorre todas las rutas `/v1` y falla si una ruta nueva no está en la matriz.

### WhatsApp del dueño, pagos y estados (v1)

El inquilino habla con el dueño por el **WhatsApp del dueño**. La app prepara el aviso; el dueño lo envía con un toque. No sale ningún mensaje de la plataforma.

- **Teléfono de contacto**: `GET` y `PUT /v1/settings/contact`. Si no se pone uno, se usa el WhatsApp del dueño.
- **Enlace y QR de cada inquilino**: `GET /v1/leases/{id}/whatsapp-link`. Abren un chat con el dueño y un saludo escrito ("Hola, soy María, de…"). No llevan montos ni ids.
- **Avisos**: `POST /v1/leases/{id}/reminders` prepara uno; los listos están en `GET /v1/notices`. `…/sent` confirma que el dueño lo envió y `…/dismiss` lo quita de la lista. Los recordatorios vencen a medianoche; la bienvenida y los recibos esperan 7 días.
- **El texto siempre coincide con el estado que ve el dueño**: dentro de los días de gracia sale el suave; el firme, solo cuando la gracia terminó.
- **Registrar pago**: `POST /v1/leases/{id}/payments`, con la cabecera `Idempotency-Key` (un UUID por formulario, el mismo si se reintenta). Un pago igual el mismo día responde 409 `possible_duplicate`; se continúa con `confirm: true`.
- **Anular pago**: `POST /v1/payments/{id}/void`, con motivo. El pago queda visible como anulado.
- **Fecha acordada**: `POST /v1/leases/{id}/promises`. Si pasa del máximo de prórroga responde 409 `extension_over_limit`; se continúa con `confirm: true`.
- **Fotos y documentos**: `POST` y `GET /v1/leases/{id}/attachments`. Nunca crean un pago ni cambian el balance.
- **Dejar de recibir avisos y volver**: `POST /v1/leases/{id}/opt-out` y `…/opt-in`.
- **Estados**: Atrasado, Pendiente, Al día y Vacío, con su detalle. Los traduce una sola función, `app/domain/visible_status.py`.
- **Propiedades**: `/v1/properties`. Tres tipos: `apartments`, `houses` y `single_house`. La casa individual crea su única unidad y no acepta otra. Una propiedad con historial no se borra: se archiva (`…/archive`) si no tiene inquilinos.
- **Agregar inquilino**: `POST /v1/properties/{id}/tenants`, sobre una unidad vacía o una nueva. Pregunta si este mes ya está pagado y si debe algo de antes. Sin fecha, el pago dice "Pagado antes de usar la app".
- **Cargo mensual**: la tarea `post_rent_charges` corre a las 00:05 y al arrancar el worker. Cobra desde el mes en que se agregó al inquilino hasta que se desvincula, aunque el contrato haya vencido. Si faltó varios días, se pone al día; correrla dos veces no repite nada.
- **Ajustar balance**: `POST /v1/leases/{id}/adjustments`, con motivo e `Idempotency-Key`. No cuenta como cobrado.
- **Desvincular**: `GET /v1/leases/{id}/unlink?moved_out_on=` muestra lo que falta y `POST` lo hace. Con deuda responde 409 `balance_owed`; con saldo a favor, 409 `credit_in_favour`, y se continúa con `confirm: true`. El mes de salida cuenta completo. Si la salida es pasada, los cargos posteriores se cancelan con un movimiento contrario.
- **Inquilinos anteriores**: su deuda sale en su propia línea y no cambia el estado de la propiedad. Anular un pago de un contrato terminado avisa antes con 409 `lease_ended_debt`.
- **Cobros**: `GET /v1/collections/summary?month=AAAA-MM` y `GET /v1/collections/report.pdf`, con `property_id` opcional. "Cobrado" es lo que cubrió la renta del mes; "Recibido", los pagos con fecha de ese mes, para compararlo con el banco.
- **Inicio**: `GET /v1/home` devuelve `today` con los avisos por enviar, las fechas acordadas de hoy, los contratos que terminan en 30 días o menos y los atrasos largos.
- **Datos que van en los avisos**: crear, cambiar o borrar una cuenta bancaria y cambiar el teléfono piden la contraseña (`current_password`) o haber entrado en los últimos 15 minutos. En el primer ingreso no se pide.

**Panel de pruebas del dueño** (solo desarrollo): <http://localhost:8000/dev/whatsapp>. Hace de pantalla del dueño hasta que la app la tenga (fase 10). Arriba está lo que hace el dueño en la app; abajo, el aviso listo como lo recibe el inquilino en su WhatsApp. Con `AUTOMATION_ENABLED=true` se llama "Simulador de WhatsApp". No tiene autenticación: solo existe con `APP_ENV` distinto de `production` y `MESSAGING_MODE=simulator`.

**Probarlo** con los datos demo:

1. Elige a Pedro Almonte y toca "Recordar ahora". Arriba aparece el aviso con su enlace `wa.me`; abajo, su texto como lo recibe Pedro. Solo funciona de lunes a sábado de 8:00 a 19:00 y nunca en feriados.
2. Toca "WhatsApp y QR": es el chat del inquilino con Carmen.
3. En "Registrar pago y fecha acordada", registra una parte. El monto del aviso se actualiza solo.
4. Anula ese pago con un motivo. El balance vuelve a ser el de antes.
5. Acuerda una fecha. Pedro pasa a "Pendiente · acordó pagar…" y el aviso listo se cancela.
6. En "Ajustar balance y desvincular" de María, toca "Ver lo que falta" y luego "Desvincular". Con Pedro no te deja: ajusta primero su balance con un motivo.
7. En "Propiedades", abre Torre Mirador. Anula un pago de Miguel Rosario, que ya se fue: avisa antes, y después sale "1 inquilino anterior debe RD$26,000".
8. "Generar reporte" abre el PDF del mes.

**Textos**: están en `backend/app/channels/whatsapp/whatsapp_templates.toml`, en tú y usted. Los que envía el dueño son `tu_asistido` y `usted_asistido`. Se validan al cargar: no pueden mencionar el portal, el asistente, ni pedir MENÚ, BAJA o ALTA.

Los archivos se guardan en `backend/storage/` (ignorado por git), bajo `org/<organización>/`.

### Lo que está apagado en v1 y cómo reactivarlo

El código y sus tests se conservan. Los tests corren con las variables en `true`.

| Qué | Variable (por defecto) | Apagado |
|---|---|---|
| Portal del inquilino: su página, `/v1/portal*` y las rutas `portal-link` | `PORTAL_ENABLED=false` | 404. No se crean enlaces |
| Número central de WhatsApp (Meta) y su webhook, asistente del inquilino, canal automático, comprobantes por revisar, confirmar o rechazar pagos, y resolver pendientes | `AUTOMATION_ENABLED=false` | 404. Todo aviso es asistido y "Automático" no se puede elegir |

Para encenderlo, pon la variable en `true` en `backend/.env` y corre `docker compose up -d --force-recreate api worker`. Las dos son independientes: con el portal apagado, los mensajes automáticos salen sin su enlace.

Antes de reactivar cualquiera de las dos en producción:

- Sus rutas no están en el cliente de la app (`include_in_schema=False`), salvo las del portal. Hay que volver a incluirlas y correr `gen-api.ps1`.
- Los avisos asistidos ya no llevan el enlace del portal, aunque esté encendido.
- Inicio ya no trae la lista de pendientes que nacen de mensajes. Solo se ven en la ficha (`pending_action`).

#### Número central y asistente (`AUTOMATION_ENABLED=true`)

En el simulador aparece el cuadro para escribir como el inquilino o el dueño: MENÚ / BAJA / ALTA, botones, listas, comprobantes y notas de voz.

- Lo que escribes se convierte en un webhook con el formato exacto de Meta y pasa por el mismo camino que el real: parser → cola RQ → idempotencia → enrutador. Necesita el `worker` levantado; la respuesta tarda unos segundos.
- Los estados vuelven por el mismo actualizador: "Entregado" al refrescar, "Leído" con el chat abierto. "Simular fallo de entrega" marca el último como fallido; "Repetir último mensaje" reenvía el mismo id para ver que no se procesa dos veces.
- **Webhook real**: `GET /webhooks/whatsapp` verifica la suscripción con `WHATSAPP_VERIFY_TOKEN`; `POST` exige la firma `X-Hub-Signature-256` con `WHATSAPP_APP_SECRET`. `MESSAGING_MODE=live` solo se acepta con `APP_ENV=production` y las cuatro variables de WhatsApp.
- En modo automático, si WhatsApp falla, el mismo aviso pasa a la lista del dueño. En producción con `MESSAGING_MODE=simulator` **todo** aviso sale asistido.
- Un comprobante sin revisar frena los recordatorios 3 días hábiles como máximo.

Plantillas en el formato de Meta, y uso mensual por organización:

```powershell
docker compose exec api python -m scripts.export_whatsapp_templates > plantillas.json
docker compose exec api python -m scripts.messaging_usage --month 2026-11
```

#### Portal del inquilino (`PORTAL_ENABLED=true`)

Una página por contrato, sin instalación ni contraseña, en `<PORTAL_URL>/i/<token>`. La pantalla vive en `mobile/src/portal/` (solo web) y su API es `/v1/portal`, con el token en el header `X-Portal-Token`. Cada acción llama al mismo servicio que usa WhatsApp (`app/services/tenant_actions.py`).

- Deja de abrir al terminar el contrato, al cambiar el teléfono del inquilino o al crear otro enlace. En todos los casos la respuesta es la misma: 404.

> **Cuidado con `PORTAL_LINK_KEY`.** Los enlaces no se guardan: se derivan con esta clave. **Si la cambias o la pierdes, todos los enlaces ya enviados dejan de funcionar al instante.** Guárdala junto a la copia de seguridad de la base y no la rotes salvo que se haya filtrado.

| Variable | Para qué | Producción, con el portal encendido |
|---|---|---|
| `PORTAL_URL` | Dirección base del portal | Subdominio propio (`https://mi.<dominio>`), distinto del panel |
| `PORTAL_LINK_KEY` | Deriva los enlaces | Obligatoria, 32+ caracteres, distinta de `SECRET_KEY` |

### Dependencias de Python

```powershell
docker compose run --rm api uv add <paquete>          # o: uv add --dev <paquete>
docker compose up -d --build                          # reconstruye la imagen con el nuevo uv.lock
```

`uv add` actualiza `backend/pyproject.toml` y `backend/uv.lock`; commitea ambos. Para subir versiones: `docker compose run --rm api uv lock --upgrade` y luego `docker compose up -d --build`.

## 2. App del propietario (`mobile/`)

Un solo código para tres destinos: iOS, Android y el panel web en el navegador.

```powershell
cd C:\dev\alquilerapp\mobile
npm install
Copy-Item .env.example .env.local
```

### Panel web (navegador de la PC)

```powershell
npm run web              # abre http://localhost:8081
```

Con el backend levantado, la pantalla "Estado del servidor" debe mostrar Servidor, Base de datos y Redis como "Funciona". En la misma PC sirve el valor por defecto `EXPO_PUBLIC_API_URL=http://localhost:8000`.

`npm run export:web` genera el panel como sitio estático (una sola página) en `mobile/dist/`.

### Teléfono (Expo Go)

1. Busca la IP de tu PC en la red local: `ipconfig` → "Dirección IPv4" (p. ej. `192.168.1.50`).
2. En `mobile/.env.local` pon `EXPO_PUBLIC_API_URL=http://192.168.1.50:8000`.
3. Abre el puerto 8000 en el firewall de Windows (PowerShell **como administrador**, una sola vez):

   ```powershell
   New-NetFirewallRule -DisplayName "AlquilerApp API 8000" -Direction Inbound -Protocol TCP -LocalPort 8000 -Action Allow -Profile Private
   ```

   Tu red Wi-Fi debe estar marcada como "Privada" en Windows.
4. Con el backend levantado (`docker compose up -d`), arranca Expo:

   ```powershell
   npx expo start
   ```

5. Escanea el QR con la cámara (iPhone) o con Expo Go (Android). Teléfono y PC en la misma Wi-Fi.

Si el teléfono no conecta con Metro (red de oficina, aislamiento de clientes): `npx expo start --tunnel`. El túnel solo cubre Metro; el backend sigue necesitando la IP local o una URL pública.

Nada secreto va en variables `EXPO_PUBLIC_*`: se incluyen en el paquete de la app y en el panel web.

Calidad:

```powershell
npm run lint
npx tsc --noEmit
npm test
```

## 3. Sitio web (`web/`)

```powershell
cd C:\dev\alquilerapp\web
npm install
npm run dev              # http://localhost:3000
npm run build            # genera el sitio estático en web/out/
npm run lint
npm run typecheck
cd ..
.\scripts\test-web-e2e-docker.ps1    # Playwright en Docker; requiere npm run build antes
```

## 4. Cliente TypeScript de la API

Los tipos de la app se generan desde el OpenAPI de FastAPI; no se escriben a mano.
Después de cambiar un endpoint o esquema del backend:

```powershell
.\scripts\gen-api.ps1
```

Regenera `backend/openapi.json` (dentro de Docker) y `mobile/src/api/schema.d.ts`. Ambos se commitean; CI falla si están desactualizados.

## Skill de diseño

El trabajo de interfaz usa el skill `ui-ux-pro-max`, incluido en este repositorio en `.claude/skills/ui-ux-pro-max/`.

- **Fuente oficial**: <https://github.com/nextlevelbuilder/ui-ux-pro-max-skill> (carpeta `.claude/skills/ui-ux-pro-max/`).
- **Versión**: v2.15.0 (etiqueta del 14 ago 2026, commit `a38d04c`). Los archivos son idénticos byte a byte a los de esa etiqueta.
- **Licencia**: MIT, © 2024 Next Level Builder. El texto está en `.claude/skills/ui-ux-pro-max/LICENSE`.
- El skill trae sus propias paletas, tipografías y estilos. **`docs/BRAND.md` manda sobre ellos** en colores, tipografía, colores de estado, textos y tono; el skill solo aporta composición, jerarquía y buenas prácticas (ver "Diseño" en [CLAUDE.md](CLAUDE.md)).
- No usar la opción `--persist` de su buscador: crea un `design-system/<proyecto>/MASTER.md` que competiría con `docs/BRAND.md`.
- Su buscador solo usa la librería estándar de Python y lee los CSV de `data/`. En este proyecto se invoca con la ruta `.claude/skills/ui-ux-pro-max/scripts/search.py` (el `SKILL.md` usa la variable `CLAUDE_PLUGIN_ROOT`, que aquí no existe).

Para actualizarlo a una versión más nueva (desde la raíz del proyecto; cambia `v2.15.0` por la etiqueta que quieras y revisa antes `SKILL.md` y `scripts/`):

```powershell
git clone --depth 1 --branch v2.15.0 https://github.com/nextlevelbuilder/ui-ux-pro-max-skill.git "$env:TEMP\uupm"
Remove-Item .claude\skills\ui-ux-pro-max -Recurse -Force
robocopy "$env:TEMP\uupm\.claude\skills\ui-ux-pro-max" .claude\skills\ui-ux-pro-max /E /XD __pycache__ /XF *.pyc
Copy-Item "$env:TEMP\uupm\LICENSE" .claude\skills\ui-ux-pro-max\LICENSE
Remove-Item "$env:TEMP\uupm" -Recurse -Force
```

## Pendientes por fase

- **Fase de la app**: el formulario del contrato pregunta "¿El contrato pacta mora?" (`late_fee_agreed`, la API no le pone valor por defecto), pide marcar el consentimiento y muestra las advertencias (`warnings`) que devuelve la API: depósito sobre 2 meses (Ley 85-25) y teléfono `+1` fuera de 809/829/849. Ninguna bloquea. El estado y su detalle vienen listos de la API (`status.label` y `status.detail`).
- **Fase de la app**: antes de eliminar la cuenta, ofrecer descargar el Excel de pagos (`GET /v1/payments/export.xlsx`).
- **Fase de la app**: guardar los tokens en `expo-secure-store` y hacer **un solo** refresh a la vez (dos refresh en paralelo con el mismo token se toman como robo y cierran la sesión). En web, guardar el token CSRF solo en memoria.
- **Fase de la app**: configurar universal links (iOS) y app links (Android) para `PANEL_URL/auth/magic`, así el enlace mágico abre la app instalada.
- **Fase 10 (pantallas del dueño)**: Inicio con `today`, "Recordar ahora", "Registrar pago" y "Anular pago", fecha acordada, "WhatsApp y QR", "Fotos y documentos", "No quiere recibir avisos" y "Me pidió volver a recibirlos", y el teléfono de contacto en Ajustes. La API ya está. [docs/mockups/fase-4b.md](docs/mockups/fase-4b.md) quedó superado en parte; lo dice arriba.
- **Fase 10 (pantallas del dueño)**: también Propiedades, "Agregar inquilino" con sus dos preguntas, "Ajustar balance", "Desvincular", "Inquilinos anteriores", Cobros y "Generar reporte". La exportación a Excel sigue en la API, pero sale de la pantalla.
- **Fase 5 (mora y avisos)**: reutilizar la tarea diaria `post_rent_charges` (`app/services/charges.py`) y solo agregarle la mora y los avisos. Nunca a contratos terminados.
- **Fase 7 (recibos)**: un pago "Pagado antes de usar la app" (`before_app`) no genera recibo automático.
- **Fase 5 (mora)**: decidir si la mora se detiene mientras hay una fecha acordada vigente. Hoy `late_fee` no mira los acuerdos.
- **Fase 7 (fecha acordada)**: marcar el acuerdo como incumplido cuando pasa sin pago y reanudar la secuencia de avisos. Hoy el estado visible ya vuelve a Atrasado, pero el acuerdo sigue activo en la base. Lo mismo si el inquilino paga todo después de la fecha.
- **Automatización (ver comprobantes)**: falta una ruta para que el dueño **abra el archivo** de un comprobante que llegó por mensaje (`messages.media_key` y `payments.file_key`). Los que sube el dueño ya se abren desde "Fotos y documentos".
- **Automatización: dominio definitivo (bloquea el envío de plantillas a Meta)**: la dirección del portal queda fija dentro del botón "Ver mi cuenta" de `bienvenida`. No enviar las plantillas a aprobación hasta tener el dominio y poner `PORTAL_URL`; cambiarlo después obliga a aprobarla otra vez. Exportarlas con el `PORTAL_URL` de producción.
- **Plantilla `bienvenida`**: confirmar con Meta que acepta una respuesta rápida seguida de un botón de URL en ese orden (así se exporta y se envía).
- **Hosting del portal (`mi.<dominio>`)**: servir solo `/i/*` (no el panel), responder `index.html` en esas rutas con `Referrer-Policy: no-referrer`, `X-Robots-Tag: noindex, nofollow` y `Cache-Control: no-store`, y **no registrar** la ruta completa en los logs del servidor ni del CDN: contiene el token.
- **Fase 4C (SMS de respaldo)**: canal SMS (real y simulador) con un texto corto y el enlace del portal, por `messaging.send` y con las mismas reglas.
- **Fase 5 (correo), solo si se reactiva el portal**: la copia formal por correo de cada aviso debe incluir el enlace del portal, insertado al enviar y nunca guardado.
- **Fase 7 (portal), solo si se reactiva el portal**: los acuerdos con fechas, los recibos en PDF y las averías también deben verse en el portal, con los mismos servicios que WhatsApp. Hoy "Pagaré en otra fecha" solo crea el pendiente `promise_to_approve`.
- **Después del piloto**: decidir con datos si vale la pena ofrecer Web Push al inquilino. En iPhone exige añadir la página a la pantalla de inicio, así que no entra en v1.
- **Revisión legal**: confirmar si algún registro de cobros (pagos, recibos) debe conservarse por ley después de eliminar la cuenta. Hoy la eliminación borra todo y solo queda `account_deletion_requests` (id de la organización, SHA-256 del correo, fechas).
- **Fase de almacenamiento**: backend S3 en `app/services/storage.py` (hoy solo disco local). Al eliminar la cuenta ya se borra la carpeta `org/<id>/`; los documentos y fotos que se agreguen deben guardarse bajo ese mismo prefijo.
- **Producción**: proveedor de correo real (hoy solo `console`, que se niega a correr en producción); correr uvicorn con `--proxy-headers` detrás del proxy para que los límites por IP vean la IP real; definir `SECRET_KEY`, `PANEL_URL` y `CORS_ORIGINS` (y `PORTAL_LINK_KEY` y `PORTAL_URL` solo si el portal está encendido).
- **Cada noviembre**: agregar los feriados del año siguiente en `backend/app/domain/data/holidays_do.toml` cuando el Ministerio de Trabajo publique el calendario. `tests/test_holidays.py` falla si faltan.
- **Fase de agentes (cobranza)**: conectar el dominio a la tarea diaria, que ya pone el cargo mensual: mora diaria (`late_fee_for_charge` + `late_fee_to_post`), secuencia de recordatorios (`reminders.reminder_template` elige el texto por el estado visible; el paso solo dice cuándo) + `messaging.send`, que ya valida y programa fuera de horario y pendientes al propietario (`escalation`).
- **Fase de conciliación**: leer el comprobante con IA y reemplazar el pendiente "envió un comprobante" (`receipt_to_review`) por `payment_to_confirm` con el pago en `reported` (`payments.report_payment`), venga de WhatsApp o del portal. El archivo ya llega validado por contenido y guardado en `messages.media_key`.
- **Fase 7 (recibos)**: subir el PDF con `LiveWhatsAppChannel.upload_media` y enviarlo como encabezado de la plantilla `recibo_enviado`.
- **Fase 8**: asistente del propietario en `app/agents/owner_assistant.py`. El enrutador ya reconoce al propietario por `users.whatsapp_phone` y guarda sus mensajes; hoy responde un texto temporal.
- **Producción (WhatsApp)**: registrar el webhook en Meta (`https://<api>/webhooks/whatsapp`, campo `messages`); enviar todas las plantillas a aprobación (`scripts.export_whatsapp_templates`; la de recibo necesita un PDF de ejemplo subido con la API de carga reanudable); confirmar `WHATSAPP_GRAPH_VERSION` vigente.
- **Precios**: desde octubre de 2026 Meta cobra también los mensajes de servicio dentro de la ventana de 24 h, no solo las plantillas. Para definir los planes, usar la vista `monthly_outbound_message_counts` o `python -m scripts.messaging_usage --month AAAA-MM` (salientes por organización, por mes y por tipo: plantilla o sesión).
- **Retención**: borrar a los 30 días los `whatsapp_inbound_events` de números desconocidos (guardan el teléfono) y limpiar `whatsapp_conversations` sin actividad.
- **Fase 7 (recibos)**: asignar `organizations.next_receipt_number` con bloqueo de fila (`SELECT ... FOR UPDATE`) dentro de la transacción de confirmación del pago, más un test de dos confirmaciones simultáneas que no repitan número. Hoy solo existe la restricción única `(organization_id, number)` en `receipts`.
- **Fase 10**: se agrega Playwright para el panel web; corre en Docker.

## Problemas conocidos en Windows

**Smart App Control** (Seguridad de Windows → Control de aplicaciones y navegador) está activo y bloquea archivos compilados sin firma: módulos de SQLAlchemy y psycopg, los lanzadores `.exe` de un `.venv` y el Chromium de Playwright. El síntoma es `An Application Control policy has blocked this file` o `spawn UNKNOWN`. Por eso:

- El backend corre y se prueba solo en Docker (sección 1). No crees un `.venv` en Windows.
- Playwright corre en Docker con `.\scripts\test-web-e2e-docker.ps1`, o en CI.

## CI

`.github/workflows/ci.yml` corre en cada push y pull request, con cuatro jobs en paralelo:

- **backend**: `uv sync --locked` (versiones exactas del lock), ruff (lint + formato), pytest contra Postgres 16 y Redis 7, chequeo del OpenAPI.
- **docker**: `docker compose up` completo y `/health` respondiendo en `localhost:8000`.
- **mobile**: lint, tsc, Jest, chequeo del cliente generado, exportación del panel web.
- **web**: lint, tsc, build estático, Playwright (Chromium).
