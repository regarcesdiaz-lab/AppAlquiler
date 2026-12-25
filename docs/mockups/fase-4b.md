# Maquetas de la fase 4B: pantallas del propietario

> **Superado en parte por la fase 4D (diciembre 2026).** En v1 el inquilino habla con el dueño por el WhatsApp del dueño, y el dueño registra los pagos. Ya no aplican: el enlace y QR del portal, "Subir comprobante" que crea un pago, confirmar o rechazar pagos, los pendientes y el modo automático. `notices_today` ahora es `today` en `GET /v1/home`. Siguen valiendo "Avisos de hoy", "Recordar ahora" y las reglas del modo asistido. Lo actual está en el [README](../../README.md).

Referencia para la fase de la app. La API ya existe y está probada; aquí se define cómo se ve y qué dice cada pantalla. Colores, tipografía y componentes: [BRAND.md](../BRAND.md).

El **portal del inquilino** no está aquí porque ya está construido (`mobile/src/portal/`). Mientras la app no tenga estas pantallas, el modo asistido se prueba en `/dev/whatsapp`.

## Reglas que valen para todas

- En el **modo asistido**, la app no envía nada: prepara el texto y el dueño lo manda desde su propio WhatsApp.
- Solo el dueño puede decir que lo envió. Abrir WhatsApp no cuenta como enviado.
- Si la API responde `can_send = false`, no hay texto ni enlace que mostrar: solo la advertencia (`warning`) y "Quitar de la lista".
- Los textos de los avisos vienen de la API, en tú o usted según el asistente. La app no los arma ni los edita.

## 1. Inicio: "Avisos de hoy"

Los avisos listos van en su propio grupo, **antes** de los demás pendientes. No se mezclan con ellos. Si `notices_today` es 0, el grupo no aparece.

**Celular**

```
┌───────────────────────────────────┐
│ Inicio                            │
│                                   │
│ ┌───────────────────────────────┐ │
│ │ Avisos de hoy (3)             │ │
│ │ Listos para enviar desde tu   │ │
│ │ WhatsApp                    › │ │
│ └───────────────────────────────┘ │
│ ┌───────────────────────────────┐ │
│ │ 2 pendientes por resolver   › │ │
│ └───────────────────────────────┘ │
│                                   │
│ Inquilinos                        │
│ Pedro Almonte          [Atrasado] │
│ Apto 302 · 12 días                │
│ …                                 │
└───────────────────────────────────┘
```

API: `GET /v1/home` → `notices_today` (conteo) e `inbox` (los demás pendientes).

## 2. Avisos de hoy

Una tarjeta por aviso. El texto se ve completo antes de enviarlo.

**Celular**

```
┌───────────────────────────────────┐
│ ‹ Inicio                          │
│ Avisos de hoy                     │
│                                   │
│ ┌───────────────────────────────┐ │
│ │ María Fernández               │ │
│ │ Apto 3B · Recordatorio        │ │
│ │                               │ │
│ │ Hola, María. Te escribe Lucía,│ │
│ │ de Inversiones Rodríguez. Te  │ │
│ │ recordamos que la renta de    │ │
│ │ Apto 3B, por RD$25,000, vence │ │
│ │ el sábado 5 de diciembre. Si  │ │
│ │ ya pagaste, sube el           │ │
│ │ comprobante en tu enlace:     │ │
│ │ https://mi…/i/…               │ │
│ │                               │ │
│ │ Si no quieres recibir avisos, │ │
│ │ entra a tu enlace y toca      │ │
│ │ "Dejar de recibir avisos".    │ │
│ │                               │ │
│ │ [    Enviar por WhatsApp    ] │ │
│ │ [       Copiar texto        ] │ │
│ │       Quitar de la lista      │ │
│ └───────────────────────────────┘ │
└───────────────────────────────────┘
```

**Al volver de WhatsApp**, la misma tarjeta pregunta (también después de "Copiar texto"):

```
│ ¿Ya se lo enviaste a María?       │
│ [     Marcar como enviado     ]   │
│ [          Todavía no         ]   │
```

**Variantes de la tarjeta**

| Caso | Qué muestra | Botones |
|---|---|---|
| Bienvenida (`kind = welcome`) | "Hola, María. Soy Lucía, asistente de Inversiones Rodríguez para el alquiler de Apto 3B. En este enlace puedes ver tu balance, los datos para pagar y subir tus comprobantes: https://mi…/i/… Guárdalo, es personal." | Los mismos |
| WhatsApp falló (`reason`) | Arriba del texto: "WhatsApp no pudo entregarlo. Envíalo tú." | Los mismos |
| El inquilino pidió no recibir avisos | "María Fernández pidió no recibir avisos. No le envíes este mensaje." Sin texto ni enlace | Quitar de la lista |
| Pasó el horario y es un recordatorio | "Ya pasó el horario de contacto. Este aviso vence hoy y no se acumula." | Quitar de la lista |
| Fuera de horario, pero aún puede salir | "Estamos fuera del horario de contacto. Puedes enviarlo el lunes 30 de noviembre desde las 8:00 a. m." | Quitar de la lista |
| Lista vacía | "No hay avisos para hoy" + "Aquí aparecen cuando toque recordar un pago." | Ninguno |

**Panel web en computadora**: lista a la izquierda (nombre, apartamento, tipo) y, a la derecha, el aviso elegido con su texto completo. "Enviar por WhatsApp" abre WhatsApp Web en otra pestaña. Al marcar uno como enviado, pasa al siguiente.

```
┌──────────────┬────────────────────────┬──────────────────────────────────────┐
│ Inicio       │ Avisos de hoy (3)      │ María Fernández                      │
│ Propiedades  │ ▌María Fernández       │ Apto 3B · Recordatorio               │
│ Cobros       │  Apto 3B · Recordatorio│                                      │
│ Ajustes      │  Pedro Almonte         │ Hola, María. Te escribe Lucía, de …  │
│              │  Apto 302 · Atraso     │                                      │
│              │  José Martínez         │ [Enviar por WhatsApp] [Copiar texto] │
│              │  Apto 1A · Bienvenida  │ Quitar de la lista                   │
└──────────────┴────────────────────────┴──────────────────────────────────────┘
```

API: `GET /v1/notices`; `POST /v1/notices/{message_id}/sent`; "Quitar de la lista" es `POST /v1/inbox/{inbox_item_id}/resolve` con `dismissed`.

## 3. Ficha: "Recordar ahora" en modo asistido

`POST /v1/leases/{id}/reminders` devuelve `status = "ready"` y el aviso en `notice`. La app abre esa misma tarjeta en una hoja, no un mensaje de "enviado". Pedirlo otra vez devuelve el mismo aviso.

Si las reglas no lo permiten, se muestra el mensaje de la API. Ejemplo: "María Fernández envió un comprobante. Revísalo antes de enviarle un recordatorio."

## 4. Ficha: enlace y QR del inquilino

```
┌───────────────────────────────────┐
│ Enlace de María                   │
│ Aquí ve su balance, los datos     │
│ para pagar y sube comprobantes.   │
│ No necesita instalar nada.        │
│                                   │
│           ┌─────────┐             │
│           │   QR    │             │
│           └─────────┘             │
│ Abierto por última vez: 2 dic     │
│                                   │
│ [        Compartir enlace       ] │
│ [         Copiar enlace         ] │
│           Crear otro enlace       │
│           Desactivar enlace       │
└───────────────────────────────────┘
```

- **Crear otro enlace** pide confirmación: "El enlace actual dejará de funcionar ahora mismo. Tendrás que enviarle el nuevo a María."
- **Desactivar enlace** pide confirmación: "María no podrá abrir su cuenta. El próximo aviso que prepares le creará un enlace nuevo."
- Si nunca se abrió: "Todavía no lo ha abierto".

API: `GET /v1/leases/{id}/portal-link` (URL + QR en PNG); `POST …/portal-link/regenerate`; `POST …/portal-link/revoke`.

## 5. Ficha: "Subir comprobante"

Para cuando el inquilino le responde al dueño por su propio WhatsApp.

```
┌───────────────────────────────────┐
│ Subir comprobante de María        │
│                                   │
│ [   Tomar foto   ] [Elegir archivo]│
│ recibo.jpg                        │
│                                   │
│ Monto                             │
│ [ RD$25,000                     ] │
│ Fecha del pago                    │
│ [ 2 dic 2026                    ] │
│                                   │
│ [        Guardar comprobante    ] │
│ Quedará por confirmar. Lo         │
│ confirmas cuando lo veas en tu    │
│ banco.                            │
└───────────────────────────────────┘
```

- El monto empieza con el balance pendiente y la fecha, con hoy.
- El pago queda **por confirmar**, nunca confirmado. Aparece en los pendientes de Inicio.
- Errores de la API: "No pudimos abrir ese archivo. Sube la foto (JPG o PNG) o el PDF del comprobante." / "El archivo pasa de 10 MB. Prueba con uno más pequeño." / "La fecha del pago no puede ser en el futuro."

API: `POST /v1/leases/{id}/receipts` (multipart: `file`, `amount`, `paid_on`).

## 6. Ficha: "No quiere recibir avisos"

Cuando el inquilino se lo pide al dueño. Confirmación: "¿María no quiere recibir avisos? Dejaremos de prepararle mensajes. Solo María puede volver a activarlos, desde su enlace." Siempre con el nombre, sin "él" ni "ella".

API: `POST /v1/leases/{id}/opt-out`.

## 7. Ajustes: cómo salen los avisos

```
┌───────────────────────────────────┐
│ Avisos a tus inquilinos           │
│                                   │
│ (•) Los envío yo                  │
│     Te preparamos cada mensaje y  │
│     lo mandas desde tu WhatsApp.  │
│                                   │
│ ( ) Automáticos                   │
│     Salen solos desde el número   │
│     de la plataforma. Si alguno   │
│     falla, te lo dejamos listo.   │
└───────────────────────────────────┘
```

Con `automatic_available = false`, "Automáticos" aparece desactivado con la línea "Todavía no está disponible."

API: `GET` y `PUT /v1/settings/notices`.

## 8. Pendientes nuevos

| Tipo | Texto | Acción |
|---|---|---|
| `receipt_to_review` | "María Fernández envió un comprobante desde su enlace. Revísalo en su ficha." | Ver comprobante |
| `receipt_to_review`, 3 días hábiles después | "El comprobante de María Fernández lleva 3 días hábiles sin revisar. Los recordatorios se reanudaron. Revísalo en su ficha." | Ver comprobante (va de primero) |
| `promise_to_approve` | "Pedro Almonte pide desde su enlace pagar el 11 de diciembre. ¿Aceptas esa fecha?" | Ver ficha (aceptar llega con los acuerdos) |
| `consent_revoked` | "María Fernández dejó de recibir avisos desde su enlace y ya no recibirá mensajes de la plataforma. Comunícate directamente con María." | Entendido |

Falta en la API: una ruta para que el dueño **abra el archivo** de un comprobante recibido. Está en los Pendientes del README.
