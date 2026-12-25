# CLAUDE.md — AlquilerApp (nombre provisional)

## Qué es este proyecto
Producto para propietarios de apartamentos y casas en República Dominicana (1 a 20 unidades) que organiza y agiliza el cobro de alquileres.
Promesa del producto: **cobrar a tiempo sin perseguir a nadie**.

### Etapas (decisión de diciembre 2026)
1. **Etapa 1 — Página web (v1, en curso).** El dueño usa la app desde el navegador del celular, la tablet o la computadora. Piloto con pocos propietarios, sin cobro de suscripción.
2. **Etapa 2 — App en las tiendas.** El mismo código de `mobile/` publicado en App Store y Google Play.
3. **Etapa 3 — SaaS.** Planes, suscripción y registro abierto al público.
4. **Automatización (en pausa, se activa cuando el piloto lo pida).** WhatsApp por la API de Meta, asistente del inquilino, lectura de comprobantes con IA, portal del inquilino y SMS.

El código es uno solo para todas las etapas. **No construyas nada de una etapa posterior sin preguntar**, pero no tomes decisiones que la impidan (multi-tenant, un solo código para web y tiendas, canales detrás de una interfaz).

### Piezas
1. **App del propietario** (`mobile/`, Expo): en la etapa 1 se publica como **web** en `app.<dominio>`, instalable en Windows y Mac como PWA, sin instaladores `.exe` ni `.dmg`.
2. **Sitio web** (`web/`, Next.js): presenta el producto, explica cómo funciona, presenta al creador y lleva a "Entrar".
3. **Backend** (`backend/`, FastAPI): API, reglas, avisos y reportes.

### Usuarios
- El **propietario** es el único usuario. Registra pagos, envía los avisos y decide.
- El **inquilino NO es usuario**: es un contacto. Nunca instala nada ni crea cuenta. **Habla con el dueño por el WhatsApp del dueño**: ahí recibe los avisos y ahí manda sus comprobantes.
- Los **agentes** trabajan en segundo plano y le dejan todo listo al dueño.

## Stack
- **Backend**: Python 3.12, FastAPI, SQLAlchemy 2.x, Alembic, Pydantic v2, PostgreSQL 16, Redis + RQ (tareas), WeasyPrint (PDF), segno (QR)
- **App del propietario**: React Native con Expo, TypeScript, Expo Router, TanStack Query. **Un solo código, tres destinos**: web (etapa 1), iOS y Android (etapa 2). La web es una PWA: manifiesto con nombre e íconos, service worker para instalarla y Web Push (VAPID)
- **Sitio web**: Next.js (App Router) con TypeScript, estático donde sea posible, optimizado para SEO y velocidad
- **Tipos compartidos**: cliente de la API generado desde el OpenAPI de FastAPI (no escribir tipos a mano dos veces)
- **Correo**: proveedor transaccional (Resend, Postmark o SES) detrás de una interfaz
- **Archivos**: almacenamiento compatible con S3; en local, disco
- **En pausa**: Meta WhatsApp Cloud API (número central) con simulador local, y API de Anthropic (Claude) para leer comprobantes
- **Tests**: pytest (backend), Jest + React Native Testing Library (app), Playwright para los flujos críticos en web
- **CI**: GitHub Actions (lint + tests en cada push)

## Estructura del repositorio (monorepo)
```
backend/
  app/
    core/        # config, db, seguridad, zona horaria
    domain/      # lógica pura: ledger, reglas, estados, urgencia (sin I/O)
    models/      # SQLAlchemy
    schemas/     # Pydantic
    api/         # routers (owner, auth; webhooks y portal apagados en v1)
    agents/      # un módulo por agente
    channels/    # asistido (v1); whatsapp, sms, email, push
    services/    # pagos, mensajes, propiedades, pdf, storage, llm
    jobs/        # tareas programadas
  tests/
mobile/          # app Expo del propietario (web en v1; iOS y Android después)
  app/           # rutas Expo Router
  src/components/  src/theme/  src/api/
web/             # sitio Next.js
.claude/skills/  # skill de diseño descargado
docs/
  BRAND.md       # guía de marca (colores, tipografía, estados, textos)
  mockups/       # maquetas de referencia
```

## Diseño
- Todo trabajo de interfaz (app y sitio) usa el **skill de diseño instalado** en `.claude/skills/` y la **guía de marca** `docs/BRAND.md`. Lee ambos antes de crear o modificar cualquier pantalla o página.
- **Prioridad**: en colores, tipografía, colores de estado, textos y tono manda `docs/BRAND.md`. En composición, jerarquía, espaciado fino y buenas prácticas de interfaz manda el skill. Si el skill sugiere un estilo que contradice la marca, se sigue la marca.
- Los tokens de diseño viven en un solo lugar por proyecto (`mobile/src/theme/`, `web/` con las mismas variables) y nunca se escriben valores sueltos en los componentes.
- Se diseña primero para celular y se adapta a tablet y computadora.

## Reglas no negociables
1. **Dinero**: nunca float. Usar `Decimal` o enteros en centavos. Moneda por defecto DOP.
2. **Zona horaria**: `America/Santo_Domingo` para toda lógica de fechas de cobro. Guardar timestamps en UTC.
3. **Solo el dueño confirma un pago.** Cuando el dueño toca "Registrar pago", lo está confirmando él. Ningún agente, IA ni archivo subido cambia un balance.
4. **La IA propone, las reglas deciden.** Toda acción de un agente pasa por el motor de reglas antes de ejecutarse.
5. **Línea de tiempo y libro de cuentas append-only**: nada se borra ni se edita. Un error se corrige con un movimiento contrario y su motivo ("Anular pago", "Ajustar balance").
6. **Consentimiento**: ningún aviso a un inquilino sin `ConsentRecord` vigente. Si pide no recibir avisos, el dueño lo marca y se detienen de inmediato. Solo se reactivan si el inquilino lo pide; el dueño lo registra con fecha y queda en la línea de tiempo.
7. **Horario de contacto**: por defecto lunes a sábado 8:00–19:00, nunca domingos ni feriados de RD.
8. **Multi-tenant**: toda tabla de negocio lleva `organization_id` y toda consulta filtra por la organización autenticada. Con tests.
9. **Datos asociados al contrato y a la unidad**, no a la persona. Si el inquilino se va, el historial se conserva.
10. **Envíos reales protegidos**: `MESSAGING_MODE=simulator|live`, por defecto `simulator`.
11. **LLM detrás de una interfaz** con un fake determinístico para tests; salidas validadas con Pydantic.
12. **Secretos** solo en variables de entorno; nunca en código, commits ni en el bundle de la app.
13. **Cuenta y privacidad**: el dueño puede eliminar su cuenta desde dentro; política de privacidad y términos enlazados; permisos (notificaciones, cámara, fotos) solo cuando se usan, explicando por qué. Es requisito de las tiendas en la etapa 2.
14. **Web**: el código específico de plataforma se aísla con archivos `.web.tsx` / `.native.tsx` o `Platform.OS`. Sesión con cookies httpOnly y protección CSRF (nunca tokens en localStorage). El service worker nunca guarda en caché respuestas de la API con datos del dueño.
15. **Canal con el inquilino = WhatsApp del dueño (v1).**
    - El enlace y el QR de cada inquilino abren un chat con el WhatsApp del dueño (`https://wa.me/<teléfono del dueño>?text=…`) con un saludo que identifica al inquilino y su unidad. No llevan token, balance ni montos.
    - Los avisos los prepara la app y los envía el dueño desde su WhatsApp con un toque (modo asistido). Los firma el dueño o la dueña con su propio nombre, en primera persona, e incluyen los datos para pagar. El nombre del asistente no se usa en v1.
    - El **portal del inquilino** (fase 4B) queda **apagado** con `PORTAL_ENABLED=false`: el código y sus tests se conservan, sus rutas responden 404 y ningún texto lo menciona. Si se reactiva: el token no se guarda, se deriva con HMAC y `PORTAL_LINK_KEY`; en la base solo quedan su hash y su nonce, y nunca aparece en mensajes, eventos, tareas ni registros.
    - El canal automático (API de Meta), el asistente del inquilino y el SMS también quedan apagados, detrás de la misma interfaz de canales.
16. **Desvincular a un inquilino** solo se permite con balance en cero. Desvincular termina el contrato y deja la unidad vacía; nunca borra datos.

## Tipos de propiedad
| Código | Nombre en pantalla | Unidades |
|---|---|---|
| `apartments` | Residencial de apartamentos | varias, "Apto X" |
| `houses` | Residencial de casas | varias, "Casa X" |
| `single_house` | Casa individual | una sola, creada automáticamente; la pantalla nunca muestra "unidad" |

Toda unidad pertenece a una propiedad.

## Estados que ve el dueño
| Estado | Cuándo | Qué hacer |
|---|---|---|
| **Atrasado** | Debe dinero y ya pasaron la fecha de pago y los días de gracia | Enviar el aviso o acordar una fecha |
| **Pendiente** | Le falta pagar la renta del mes, completa o en parte, y todavía está a tiempo: no ha vencido, está en los días de gracia o tiene una fecha acordada | Esperar o recordarle |
| **Al día** | No debe nada | Nada |
| **Vacío** | La unidad no tiene inquilino | Agregar inquilino |

- El motor conserva sus estados internos (`overdue`, `pending_confirmation`, `promise`, `upcoming`, `paid`, `vacant`). Una sola función de `domain/` los traduce a estos cuatro; las pantallas nunca los traducen por su cuenta.
- El detalle va en texto junto al estado: "Pendiente · vence el 26 dic", "Pendiente · acordó pagar el 26 dic", "Atrasado · 12 días".
- El estado de una propiedad es el más urgente de sus unidades: Atrasado, luego Pendiente, luego Al día. Solo es Vacío si todas lo están.

## Alcance v1 — etapa 1 (no construir nada fuera de esto sin preguntar)
- **Secciones**: Inicio, Propiedades, Cobros, Ajustes, ficha del inquilino y primer ingreso. No hay bandeja de "Pendientes".
- **Inicio**: cobrado contra esperado, "Avisos de hoy" (avisos por enviar, fechas acordadas que vencen hoy, contratos por terminar, atrasos largos) e inquilinos por urgencia.
- **Propiedades**: lista de propiedades; al tocar una se abren ahí mismo sus inquilinos, "Agregar inquilino" y "Desvincular". "Agregar propiedad" pide el tipo.
- **Cobros**: total del mes y lista por propiedad; al tocar una se abren ahí mismo los pagos de sus inquilinos. "Generar reporte" en PDF.
- **Ficha**: "Registrar pago", "Recordar ahora", "Fotos y documentos" (no cambian el balance), "WhatsApp y QR", "Desvincular", historial.
- **Agentes**: cobranza (prepara los avisos) y recibos en PDF.
- **Correo**: resumen diario al dueño cuando tiene avisos por enviar; constancia formal opcional al inquilino.
- **Sitio web**: inicio, cómo funciona, sobre el creador, preguntas frecuentes, contacto, privacidad, términos, eliminación de cuenta y "Entrar".
- **Etapa 2**: tiendas, página de descarga con QR a las tiendas. **Etapa 3**: planes, precios y suscripción. **Automatización**: ver arriba.
- **Fuera de alcance**: contratos con firma, evaluación de inquilinos, depósitos e inspección, expediente legal, llamadas con IA, pasarela de pagos propia, módulo de venta, administradoras multiusuario, instaladores `.exe` / `.dmg`.

## Idioma y tono
- Código y comentarios: inglés.
- Textos para usuarios (app, sitio, WhatsApp, correo, PDF): español dominicano neutro, cordial, frases cortas.

## Forma de trabajar
- Antes de cada fase, proponer un plan corto y esperar aprobación.
- Escribir tests junto con el código.
- Preguntar antes de agregar una dependencia nueva.
- El backend se ejecuta y prueba siempre en Docker (Smart App Control activo en Windows).
- Lo que se apaga se apaga con una variable; no se borra código probado sin preguntar.
- Al terminar una fase: correr tests, resumir lo hecho y lo pendiente, y sugerir el mensaje de commit.
