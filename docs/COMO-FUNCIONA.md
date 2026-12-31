# Cómo funciona la fase 4E

Explicación para quien no programa. Todas las personas, teléfonos y montos son inventados.

Esta fase construyó la parte que calcula y guarda. Las pantallas de la app llegan en la fase 10. Mientras tanto, todo se usa desde el **panel de pruebas**, una página que solo existe en tu computadora.

## 1. Qué puede hacer la app ahora

1. **Organiza por propiedad**: residencial de apartamentos, residencial de casas o casa individual.
2. **Pone sola la renta de cada mes**, desde el mes en que agregas al inquilino hasta que lo desvinculas.
3. **Desvincula a un inquilino** cuando no debe nada, y guarda su historial en "Inquilinos anteriores".
4. **Ajusta un balance con un motivo**, por ejemplo "Se fue sin pagar".
5. **Muestra los cobros del mes por propiedad** y los entrega en un reporte PDF.

## 2. Un ejemplo de principio a fin: Pedro se va debiendo

Pedro Almonte vive en el Apto 302 de Torre Mirador. Debe RD$31,500: la renta de RD$30,000 y RD$1,500 de mora. Se fue sin pagar.

### Qué toca el dueño y qué pasa por dentro

| El dueño… | La app… | Archivos |
|---|---|---|
| 1. Abre a Pedro, pone la fecha de salida y toca **"Ver lo que falta"** | Suma lo que debe y muestra RD$31,500. No guarda nada | `simulator.html` → `dev_simulator.py` → `lease_money.py` → `services/unlink.py` → `domain/unlink.py` |
| 2. Toca **"Desvincular"** | Hace la misma cuenta. Como debe, responde que no, y nada cambia | Los mismos |
| 3. Escribe el motivo "Se fue sin pagar" y toca **"Ajustar balance"** | Anota un movimiento de −RD$31,500. Pedro pasa a deber RD$0 | `lease_money.py` → `services/adjustments.py` |
| 4. Toca **"Desvincular"** otra vez | Vuelve a sumar, da cero y termina el contrato | `lease_money.py` → `services/unlink.py` |

Es como una oficina:

- `simulator.html` es el mostrador donde el dueño toca los botones.
- `dev_simulator.py` y `lease_money.py` son la recepción: reciben el pedido y revisan que esté completo.
- La carpeta `services/` es quien hace el trabajo.
- La carpeta `domain/` es la calculadora: solo aplica las reglas.
- La base de datos es el archivo donde queda todo escrito.

Cuando existan las pantallas de la app, reemplazarán a los dos primeros archivos. Lo demás se queda igual.

### Qué queda guardado

**En el libro de cuentas**, sin borrar nada:

| Movimiento | Monto | Motivo |
|---|---:|---|
| Renta de diciembre | RD$30,000 | |
| Mora de diciembre | RD$1,500 | |
| Ajuste de balance | −RD$31,500 | Se fue sin pagar |
| **Balance** | **RD$0** | |

**En la línea de tiempo**, dos hechos con su fecha y con quién los hizo: el ajuste y la salida. La salida también guarda hasta cuándo era el contrato original.

**En el contrato**: queda terminado, con la fecha de salida. El Apto 302 pasa a "Vacío" y Pedro aparece en "Inquilinos anteriores".

**En los cobros de diciembre**: los RD$30,000 de renta salen como "Ajustado", nunca como "Cobrado", porque ese dinero no entró.

## 3. Los archivos más importantes

Las rutas parten de `backend/`.

| Archivo | Qué hace | Si no existiera |
|---|---|---|
| `alembic/versions/0007_properties_and_unlink.py` | Prepara la base de datos para esta fase | La base no tendría dónde guardar el tipo de propiedad, los motivos ni el mes inicial de cobro |
| `app/domain/property_types.py` | Define los tres tipos y cómo se llama cada unidad | La app no sabría decir "Apto 5", "Casa 5" o solo el nombre de la casa |
| `app/domain/ledger.py` | Suma el balance y decide qué deuda cubre cada pago | No se sabría cuánto debe nadie |
| `app/domain/unlink.py` | Calcula qué falta pagar o qué se cancela al salir | No se podría saber si alguien puede desvincularse |
| `app/services/properties.py` | Crea, edita, archiva y borra propiedades | No se podrían agregar propiedades, y nada impediría borrar una con historial |
| `app/services/leasing.py` | Agrega a un inquilino con su contrato, su consentimiento y las dos preguntas | No se podría agregar a nadie, ni a mano ni desde Excel |
| `app/services/charges.py` | Pone la renta de cada mes, sin repetirla | Nadie debería la renta nueva y todos saldrían al día |
| `app/jobs/daily.py` | Despierta esa tarea cada noche a las 12:05 | La renta solo se pondría al agregar o desvincular a alguien |
| `app/services/adjustments.py` | Guarda los ajustes con su motivo | Quien se va sin pagar no se podría desvincular nunca |
| `app/services/unlink.py` | Termina el contrato, solo con balance en cero | El inquilino seguiría activo y se le cobraría cada mes |
| `app/services/payments.py` | Registra y anula pagos, y avisa si anular deja una deuda | No se podría anotar que alguien pagó |
| `app/services/collections.py` | Calcula los cobros del mes una sola vez para todas las pantallas | Inicio, Propiedades, Cobros y el PDF se quedarían sin totales |
| `app/services/report.py` | Convierte esos cobros en el PDF | No habría reporte |
| `app/api/v1/properties.py`, `lease_money.py` y `collections.py` | Son las puertas de entrada: reciben los pedidos y comprueban de qué dueño son | Nadie podría usar lo anterior desde una pantalla |
| `app/api/dev_simulator.py` y `app/api/static/simulator.html` | Son el panel de pruebas | No podrías probar nada hasta la fase 10 |
| `app/demo.py` | Crea los datos inventados | El panel saldría vacío |

Tests y archivos generados: `backend/tests/` comprueba que todo lo anterior siga funcionando; `backend/openapi.json`, `backend/uv.lock` y `mobile/src/api/schema.d.ts` los escribe la computadora y no se editan a mano.

## 4. Las 3 decisiones más importantes

### 1. Nada se borra: un error se corrige con otro movimiento
Anular un pago, perdonar una deuda o cancelar un mes agrega una línea contraria con su motivo. La línea original se queda.

**Por qué**: con dinero de por medio, siempre debes poder ver qué pasó, cuándo y quién lo hizo.

### 2. La renta empieza el mes en que agregas al inquilino y termina cuando lo desvinculas
Si alguien vive ahí desde 2024, la app no le inventa dos años de deuda. Lo que ya debía entra como una sola línea, "Balance anterior". Si su contrato venció y sigue viviendo ahí, se le sigue cobrando.

**Por qué**: lo que cuenta es que la persona vive ahí, no la fecha del papel.

### 3. Los totales se calculan en un solo lugar, y "Cobrado" no es lo mismo que "Recibido"
- **Cobrado**: lo que cubrió la renta de este mes, sin importar cuándo se pagó.
- **Recibido**: los pagos con fecha de este mes, cubran lo que cubran.

**Por qué**: si cada pantalla sumara por su cuenta, tarde o temprano darían números distintos. Y si alguien paga noviembre en diciembre, "Recibido" es el número que puedes comparar con tu banco.

## 5. Cómo probarlo tú mismo

### Preparar

1. Abre **Docker Desktop** y espera a que diga que está funcionando.
2. Abre PowerShell y corre estos comandos, uno por uno:

   ```powershell
   cd C:\dev\alquilerapp
   ```
   ```powershell
   docker compose up -d --build
   ```
   ```powershell
   docker compose exec api alembic upgrade head
   ```
   ```powershell
   docker compose exec api python -m scripts.seed_demo --reset
   ```

   El último borra los datos demo y los crea de nuevo. Úsalo cada vez que quieras empezar de cero.
3. Abre <http://localhost:8000/dev/whatsapp>. No pide usuario ni clave.

Los datos demo se crean según el día en que los cargas. Por eso algunos montos y fechas pueden ser distintos a los de aquí.

### Prueba 1: desvincular a alguien que no debe
1. En "Números de prueba", elige a **María Fernández**.
2. Abre "Ajustar balance y desvincular" y toca **"Ver lo que falta"**. Debe decir "No debe nada".
3. Toca **"Desvincular"**.
4. En "Propiedades", abre **Residencial Las Palmas**. El Apto 1A está "Vacío" y María está en "Inquilinos anteriores".

### Prueba 2: desvincular a alguien que debe
1. Elige a **Pedro Almonte**, toca **"Ver lo que falta"** y luego **"Desvincular"**. Abajo sale cuánto debe y no te deja.
2. En "Ajustar balance", deja el monto que aparece y toca el botón sin motivo. Tampoco te deja.
3. Escribe "Se fue sin pagar" y toca **"Ajustar balance"**. Pedro pasa a "Al día".
4. Toca **"Ver lo que falta"** y **"Desvincular"**. Ahora sí.

### Prueba 3: anular el pago de alguien que ya se fue
1. Abre **Torre Mirador** y busca a **Miguel Rosario** en "Inquilinos anteriores".
2. En uno de sus pagos, escribe un motivo y toca **"Anular pago"**.
3. Abajo sale el aviso de que quedará debiendo RD$26,000. Toca **"Continuar de todas formas"**.
4. Aparece "1 inquilino anterior debe RD$26,000". El Apto 401 sigue "Vacío" y el estado de la propiedad no cambia por esa deuda.

### Prueba 4: agregar a alguien que ya vivía ahí
1. Abre **Residencial Los Pinos** y luego "Agregar inquilino". La Casa 2 ya está elegida.
2. Pon un nombre inventado, el teléfono `809 555 0177`, una renta de 15000 y un inicio de contrato de 2024.
3. Marca "¿Este mes ya está pagado?" y pon 4000 en "¿Te debe algo de antes?".
4. Toca el botón sin marcar "Aceptó recibir avisos". Dice "Revisa los datos", porque el consentimiento es obligatorio.
5. Márcalo y toca otra vez. Sale "Atrasado" por los RD$4,000 de antes, y no por la renta de este mes.

### Prueba 5: la casa individual
1. Abre **Casa de Jarabacoa**.
2. Comprueba que no aparece "Agregar inquilino": ya tiene uno, y esa casa solo admite una unidad.

### Prueba 6: el reporte
1. Toca **"Generar reporte"** debajo de la lista de propiedades. Se abre el PDF.
2. Comprueba que Esperado = Cobrado + Ajustado + Por cobrar. "Ajustado" solo sale si hiciste algún ajuste.
3. Compara el Cobrado y el Esperado con los del panel. Deben ser iguales.

### Correr los tests

```powershell
.\scripts\test-backend-docker.ps1
```

Tarda unos minutos. Si termina sin una línea roja de error, todo está bien.
