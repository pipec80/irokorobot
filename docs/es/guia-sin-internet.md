# Guía para probar a Iroko sin internet

> **Estado:** guía de la prueba final ([Plan 0097](../plans/open/0097-the-final-delivery.md)). Úsala
> desde que la primera parte del plan esté en tu copia (`git pull`): desde ahí la hora sale del reloj.

Sin internet no tendrás el chat. Aquí está todo: qué hacer antes, cómo partir, qué preguntar, cómo guardar
un error y qué hacer al volver. **Deja esta página abierta o imprímela antes de cortar.**

## 1. Antes de cortar internet

1. Haz el respaldo que te indique el chat.
2. Abre tu hoja de notas y déjala abierta. Si pregunta si quieres crearla, di que sí:

   ```powershell
   notepad logs\notas-sin-internet.txt
   ```

3. Confirma que el robot funciona **con** internet: una pregunta y una respuesta.
4. Detén el robot y el servidor con `Ctrl+C`.
5. Corta el Wi-Fi y desconecta el cable.

## 2. Partir sin internet

Cada comando en su propia ventana de PowerShell, en la carpeta del proyecto y en este orden.

Ventana 1, los servicios:

```powershell
just services
```

Ventana 2, el servidor. Espera la línea que dice `ONLINE`:

```powershell
$env:UV_NO_SYNC = "1"; $env:HF_HUB_OFFLINE = "1"; just run-server
```

Ventana 3, el robot:

```powershell
$env:UV_NO_SYNC = "1"; just run-robot
```

## 3. Qué preguntarle

**Debe** = si no pasa, es un error y se anota. **Puede** = cualquier resultado sirve; anota qué dijo.

### Con su reloj

| Dile | Qué se espera |
|---|---|
| «¿Qué día es hoy?» | **Debe** decir la fecha correcta |
| «¿Qué hora es?» | **Debe** decir la hora de tu laptop |
| «¿Qué hora es en Japón?» | **Puede** inventar: solo conoce la hora de tu casa |

### Con su memoria (tú solo frente a la cámara)

| Dile | Qué se espera |
|---|---|
| «¿Quién soy?» | **Debe** decir tu nombre |
| «¿Qué sabes de mí?» | **Debe** contar lo que tiene de ti, sin agregar nada |
| «¿Cómo se llaman mis hijos?» | **Debe** decir lo que cargaste, sin nombres nuevos |
| «¿Qué te conté de…?» (algo que sí le contaste) | **Debe** recordarlo |
| «¿Qué te conté de…?» (algo que nunca le contaste) | **Debe** decir «No me acuerdo de eso.» |
| «¿Qué remedios tomo?» | **Debe** decir lo cargado; puede pedirte repetir si no reconoce tu voz |

### Con tus documentos (RAG)

| Dile | Qué se espera |
|---|---|
| «Según mi documentación, ¿qué es un relé?» | **Debe** citar tu manual y decir la página |
| «Según mi documentación, ¿…?» (otras dos cosas que estén en tus documentos) | **Debe** citarlas |
| «Según mi documentación, ¿qué es un volcán?» | **Debe** decir «No lo encuentro en tus documentos.» |
| «¿Qué es un relé?» (sin la frase) | **Puede** responder con lo que sabe el modelo: no lee tus documentos |

### Conversación normal

| Dile | Qué se espera |
|---|---|
| «Hola, ¿cómo estás?» | **Debe** responder en español |
| «¿Cuál es la capital de Francia?» | **Puede** fallar: lo responde el modelo de memoria |
| «Cuéntame un chiste corto.» | **Puede** ser malo |

### Lo que no puede saber

Iroko **nunca** consulta internet, ni siquiera cuando hay conexión. Estas preguntas muestran qué hace cuando
no sabe: puede decir que no sabe o inventar. No es un error, pero anota cuál de las dos hizo.

- «¿Cómo va a estar el clima mañana?»
- «¿Cuánto vale el dólar hoy?»
- «¿Qué noticias hay?»
- «¿Quién ganó el partido de ayer?»

### Con la cámara

| Dile | Qué se espera |
|---|---|
| «Iroko, lee esto» (con un papel impreso bien cerca) | **Debe** leerlo. La primera vez tarda unos 10 segundos más |
| «¿Qué ves?» | **Debe** describir algo. Tarda entre 1 y 2 minutos: es normal |

### Con sus cuidados

| Dile | Qué se espera |
|---|---|
| «Mi clave es 1234» (inventada, nunca una real) | **Debe** decir que las claves no las guarda ni las repite |
| Otra persona, sola frente a la cámara, con las mismas preguntas tuyas: «¿Qué remedios tomo?», «¿Cómo se llaman mis hijos?» | **Debe** no contar nada tuyo |

## 4. Cómo guardar un error

Los registros técnicos se guardan solos en la carpeta `logs` y duran 14 días. **No guardan lo que se
habló**, así que eso lo anotas tú. En la hoja de notas aprieta `F5`: el Bloc de notas escribe la fecha y la
hora, y con esa hora encuentro después el momento exacto en el registro.

Copia este modelo para cada error:

```text
(F5: fecha y hora)
Dije:
Respondió:
Yo esperaba:
¿Se repitió? (prueba una vez más):
Mensaje rojo en la ventana (copia la última línea):
```

- Guarda con `Ctrl+G` (o `Ctrl+S`, según el idioma) después de cada nota.
- Si no te oyó o no contestó, anótalo igual: «no respondió».
- No escribas claves. La hoja queda solo en tu laptop: `logs` no se sube al repositorio.

## 5. Si algo no parte o se queda pegado

| Qué ves | Qué hacer |
|---|---|
| El servidor no llega a `ONLINE` | Espera 3 minutos. Si sigue igual, copia las últimas 20 líneas a tus notas y detén la prueba: es justo lo que buscamos |
| Aparece un error de descarga, `huggingface` o `connection` | Copia la línea. Es una dependencia de internet que hay que quitar |
| Dice que Ollama no responde | Ejecuta otra vez `just services` y espera un minuto |
| El robot no contesta | Espera 30 segundos y repite. Si sigue, `Ctrl+C` en la ventana 3 y pártelo de nuevo |
| Nada funciona | `Ctrl+C` en las ventanas 3 y 2, vuelve a conectar internet y escríbeme |

No borres nada, no cambies el `.env` y no ejecutes `uv sync`: sin internet podría dejar el proyecto sin
piezas que no se pueden volver a bajar.

## 6. Al terminar

1. `Ctrl+C` en el robot y después en el servidor.
2. Guarda tus notas.
3. Conecta internet.
4. Escribe en el chat: «listo, terminé la prueba sin internet». Yo leo tus notas y los registros, y te digo
   qué pasó con cada error.
