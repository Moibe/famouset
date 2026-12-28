# famouset

Le das el nombre de un famoso y te regresa su foto. API (FastAPI), puerto 8009.

Su página está en https://famouset.splashmix.ink (repo [famouset-front](https://github.com/Moibe/famouset-front)).

```bash
python -m venv .venv
.venv/Scripts/activate
pip install -r requirements.txt
cp .env.example .env      # y llena WIKIMEDIA_CONTACTO (ANTHROPIC_API_KEY es opcional)
uvicorn main:app --reload --port 8009
```

| Endpoint | Qué regresa |
| --- | --- |
| `GET /foto?nombre=salma hayek` | JSON: nombre, descripción, `foto_url`, autor, licencia y fuente |
| `GET /foto/imagen?nombre=salma hayek` | La pura imagen, para usarla directo en un `<img src>` |
| `GET /foto?nombre=james bond&actor=roger moore` | Con un personaje, otro de los que lo interpretan. También en `/foto/imagen` |
| `GET /health` | `{"status": "ok"}` |

- Si hay homónimos, regresa al más famoso (el más visitado en la Wikipedia en español). Si nadie se llama así tal cual,
  sirve quien tiene más apellidos: «Karla Díaz» es Karla Díaz-Leal Arreguín.
- Si nadie se llama así («Anahí de RBD», «Shakria», «el vocalista de Maná»), Claude dice de quién se trata
  (`ia.py`, modelo Haiku 5.5) con ayuda de lo que la Wikipedia encuentra con ese texto. Solo da el nombre: la
  persona y su foto siempre salen de Wikimedia. Cuesta unos 25 centavos de dólar por cada mil preguntas y pregunta
  máximo 500 veces al día.
- Con un personaje («Luke Skywalker», «Shrek») sale la foto de quien lo interpreta o le da la voz; también lo dice
  Claude, o Wikidata cuando es un apodo de esa persona («Terminator», «La Chilindrina»). Si una persona real se llama
  igual, gana lo más famoso: «James Bond» es el agente, no el ornitólogo.
- Entonces el JSON trae `personaje`: su nombre, si es su `voz`, la liga a su artículo y `otros`, los demás que lo
  interpretan (hasta 8, los más visitados primero). Esa lista es de Wikidata y no todos los personajes la tienen.
- A quien lo actúa se le busca una foto de cuando lo hizo: «Luke Skywalker» es el Mark Hamill de 1978 y no el de hoy.
  Claude dice en qué año empezó, Commons da sus fotos de esos años y Claude escoge en cuál se parece más al personaje.
  Cuesta unos 45 centavos de dólar por cada mil, y la primera vez tarda unos 8 segundos. Si no hay ninguna buena, se
  queda la de siempre.
- Sin `ANTHROPIC_API_KEY`, o si la IA falla, contesta una búsqueda de respaldo que a veces da a otra persona.
- `404` si no se encontró a nadie con foto; `503` si Wikimedia falla o nos limita.
- Las fotos son de Wikimedia Commons. Casi todas sus licencias piden mostrar el autor y la licencia.
- Lo encontrado se guarda para siempre en `famouset.db` y sale al instante. Si ya tiene 30 días, primero se contesta y
  luego se vuelve a buscar, por si cambió la persona o su foto. Lo que no se encontró, o lo contestó el respaldo, solo
  se guarda 1 día. El archivo se puede borrar sin problema.
- CORS: solo `https://famouset.splashmix.ink` puede leer la API desde el navegador (un `<img src>` funciona en cualquier sitio).
- Docs: http://127.0.0.1:8009/docs

## Deploy

Cada push a `main` despliega al droplet (`.github/workflows/deploy.yml`): pm2 `famouset`, uvicorn en
`127.0.0.1:8009`. nginx lo publica en `famouset-api.splashmix.ink` (repo `nx-routes`).
