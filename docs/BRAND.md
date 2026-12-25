# Guía de marca de AlquilerApp

Referencia de marca del proyecto. Se usa junto con el skill de diseño instalado en Claude Code.
**Regla de prioridad:** en colores, tipografía, colores de estado, textos y tono manda esta guía; en composición, jerarquía y buenas prácticas de interfaz manda el skill de diseño.

## Personalidad
La app maneja dinero y relaciones entre personas. Debe transmitir **confianza, calma y claridad**. Se parece más a una buena app bancaria que a una red social.
- Seria pero cálida. Nunca infantil ni recargada.
- El propietario típico tiene entre 40 y 70 años: textos grandes, botones amplios y nada escondido detrás de gestos difíciles.
- Cada pantalla responde una sola pregunta y tiene como máximo una acción principal.

## Lo que NO hacer
- Nada de gradientes morados, efectos de brillo, glassmorphism ni ilustraciones genéricas de "startup de IA".
- Nada de emojis en la interfaz.
- Nunca comunicar un estado solo con color: siempre acompañarlo de texto ("Atrasado", "Al día").
- No llenar las pantallas con métricas: si un número no lleva a una decisión, no va.
- No usar textos en inglés en la interfaz.
- No prometer que la app envía sola: en v1 el dueño envía cada aviso con un toque.

## Color (tokens)
Definir como tokens en `mobile/src/theme/colors.ts` y como variables CSS en `web/`. Soportar modo claro y oscuro.

| Token | Claro | Oscuro | Uso |
|---|---|---|---|
| `brand` | #0E5E6F | #5FB3C2 | Botón principal, enlaces, marca |
| `brandSoft` | #E6F2F4 | #0F3540 | Fondos de marca suaves |
| `bg` | #F7F7F5 | #121414 | Fondo de pantalla |
| `surface` | #FFFFFF | #1C1F1F | Tarjetas |
| `border` | #E4E4E0 | #2E3333 | Bordes finos |
| `text` | #1A1D1D | #F2F2F0 | Texto principal |
| `textMuted` | #5E6666 | #A3ABAB | Texto secundario |

### Colores de estado (siempre con texto)
El dueño ve **cuatro estados**. Su significado exacto está en `CLAUDE.md`.

| Estado visible | Token | Texto claro | Fondo claro | Texto oscuro | Fondo oscuro |
|---|---|---|---|---|---|
| **Atrasado** | `overdue` | #B42318 | #FEF3F2 | #FDA29B | #55160C |
| **Pendiente** | `pending` | #B54708 | #FFFAEB | #FEC84B | #4E1D09 |
| **Al día** | `paid` | #067647 | #ECFDF3 | #75E0A7 | #053321 |
| **Vacío** | `vacant` | #5E6666 | transparente con borde #E4E4E0 | #A3ABAB | transparente con borde #2E3333 |

- La etiqueta es siempre la misma palabra. El detalle va al lado o debajo, en texto secundario: "vence el 26 dic", "acordó pagar el 26 dic", "12 días".
- Los tokens `pending_confirmation`, `promise` y `upcoming` ya no se usan en pantalla. Se conservan solo para la automatización.

Contraste mínimo WCAG AA en todo texto, en ambos modos.

## Tipografía
- Fuente: Inter (expo-google-fonts en móvil, next/font en web). Dos pesos: 400 y 600.
- Escala móvil: título de pantalla 28, título de sección 20, cuerpo 17, secundario 15, mínimo 13 (solo metadatos).
- Respetar el tamaño de letra del sistema (Dynamic Type / escalado de fuente); probar al 130 %.
- Montos: cifras tabulares, formato `RD$25,000` (sin decimales si son ,00). Fechas cortas: `1 nov`, largas: `viernes 1 de noviembre`.

## Espacio, forma y toque
- Escala de espacios: 4, 8, 12, 16, 24, 32, 48.
- Radios: 8 controles, 12 tarjetas, 999 chips.
- Área táctil mínima 48×48. Separación mínima entre botones de 8.
- Sombras casi inexistentes; separar con bordes finos y espacio.

## Componentes base (crear una vez, reutilizar siempre)
- `ScreenHeader`: título grande + acción opcional a la derecha.
- `MonthSummary`: monto cobrado vs esperado, barra de progreso y texto "de RD$X". Igual en Inicio y en Cobros.
- `TodayCard`: "Avisos de hoy (N)" que abre lo que hay que hacer hoy. Sustituye a `InboxBanner` y `PendingCard`.
- `StatusChip`: color + texto del estado.
- `PropertyRow`: nombre, "Tipo · 4 de 5 ocupadas", estado más urgente y flecha. Al tocarla se abre ahí mismo y muestra sus inquilinos; solo una abierta a la vez. En Cobros muestra "RD$X de RD$Y" en lugar del estado.
- `TenantRow`: nombre, "Apto X · detalle", chip a la derecha. Toda la fila es tocable.
- `StatTile`: etiqueta pequeña + número (para la ficha).
- `Timeline`: lista vertical de eventos con fecha corta.
- `ReportButton`: "Generar reporte", con estado de carga mientras se prepara el PDF.
- `PrimaryButton` (uno por pantalla), `SecondaryButton`, `TextButton`. Las acciones delicadas ("Desvincular", "Anular pago") van en texto rojo #B42318, siempre con confirmación.
- `EmptyState`: título que invita, una línea de explicación y una acción.
- `FilterChips`: filtros rápidos horizontales.

## Diseño adaptable (celular, tablet y computadora)
- Celular (< 600 de ancho): navegación inferior con 4 pestañas; la ficha se abre como pantalla nueva.
- Tablet y computadora (≥ 600): navegación lateral; lista a la izquierda (~40 %) y ficha a la derecha. Ancho máximo de contenido de lectura ~720.
- Etapa 1: probar en Chrome y Edge a 375, 768 y 1280, y en Safari de iPhone. Etapa 2: iPhone pequeño y grande, Android mediano, iPad vertical y horizontal.

## Textos (microcopy)
- Botones con verbo: "Registrar pago", "Agregar propiedad", "Agregar inquilino", "Generar reporte". Nunca "OK" ni "Enviar".
- "Registrar pago" es para anotar que el inquilino pagó. "Fotos y documentos" es para guardar imágenes; nunca cambia el balance, y la pantalla lo dice.
- Errores: qué pasó y qué hacer. "Pedro debe RD$31,500. Para desvincularlo, registra su pago o ajusta el balance."
- Estados vacíos como invitación: "Agrega tu primera propiedad" + "Toma 2 minutos".
- Tratar al propietario de "tú" salvo que se configure lo contrario.
- En una casa individual, nunca escribir "unidad" ni "Apto".

## Sitio web
- Mismos tokens y tipografía que la app: el sitio y la app deben sentirse como la misma marca.
- Estilo editorial y sobrio: mucho espacio, titulares claros, capturas reales de la app.
- Estructura de la página de inicio (etapa 1): titular con la promesa → subtítulo → "Entrar" y "Quiero probarla" → captura de la app → 3 beneficios → cómo funciona en 3 pasos → lo que vive el inquilino (WhatsApp) → preguntas frecuentes. Los botones de las tiendas entran en la etapa 2 y los planes en la etapa 3.
- Página "Sobre el creador": foto profesional, historia breve, experiencia y por qué creó la app. Tono personal, en primera persona.
- Rendimiento: imágenes optimizadas, Lighthouse ≥ 90 en todo.

## Accesibilidad
- Etiquetas de accesibilidad en todo elemento tocable (VoiceOver / TalkBack).
- `PropertyRow` anuncia si está abierta o cerrada y funciona con teclado.
- Orden de lectura lógico.
- Animaciones cortas y respetando "reducir movimiento".
