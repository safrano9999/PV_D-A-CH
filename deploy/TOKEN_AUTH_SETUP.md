# Token-Auth Setup für PV D-A-CH

Anleitung: Token-basierter Zugang über `auth.kleinekuehe.de` als Alternative zu Google OAuth / Email Login.

## Architektur

```
User → auth.kleinekuehe.de (Token eingeben)
         ↓ POST /auth
    Cloudflare Worker validiert Token
         ↓ gültig → Session-Cookie setzen
    Worker = Reverse Proxy
         ↓ fetch mit CF-Access Service Token Headers
    pvdach.kleinekuehe.de (durch Access-Wall durch)
         ↓
    Content wird an User durchgereicht
```

## Voraussetzungen

- Cloudflare-Account mit Zone `kleinekuehe.de`
- Cloudflare Access Application für `pvdach.kleinekuehe.de` (bereits vorhanden)
- Service Token in Cloudflare Zero Trust (bereits vorhanden: `pvdach-token-login`)

---

## 1. Service Token erstellen (falls nicht vorhanden)

1. **Cloudflare Dashboard** → Zero Trust → Access → Service Tokens
2. **Create Service Token** klicken
3. Name: `pvdach-token-login`, Duration: **Non-Expiring**
4. **Client ID** und **Client Secret** kopieren und sichern

## 2. Access Policy auf Service Auth setzen

> Wichtig: Die Policy muss **Service Auth** als Action haben, nicht "Allow".
> Mit "Allow" werden Service Token Headers ignoriert.

1. Zero Trust → Access Controls → Applications
2. App `pvdach.kleinekuehe.de` öffnen (Kebab-Menü → Configure)
3. Tab **Policies**
4. Policy `service action token` aufklappen → **Configure**
5. **Action** Dropdown von "Allow" auf **"Service Auth"** ändern
6. Include: Service Token → `pvdach-token-login` auswählen
7. **Save**

## 3. Cloudflare Worker erstellen

1. Dashboard → Workers & Pages → Create → Create Worker
2. Name: `pvdach-token-auth`
3. Code aus `worker/worker.js` einfügen
4. **Deploy**

## 4. Worker-Variablen setzen

1. Worker → Settings → Variables and Secrets → **Edit**
2. Folgende Variablen setzen:

| Variable | Typ | Wert |
|---|---|---|
| `CF_ACCESS_CLIENT_ID` | Secret | Client ID aus Schritt 1 |
| `CF_ACCESS_CLIENT_SECRET` | Secret | Client Secret aus Schritt 1 |
| `VALID_TOKENS` | Secret | Das Token das User eingeben (z.B. aus `openssl rand -base64 32`) |
| `TARGET_URL` | Plaintext | `https://pvdach.kleinekuehe.de` |

3. **Deploy** klicken

## 5. Custom Domain zuweisen

1. Worker → Settings → Domains & Routes → **Add** → Custom Domain
2. Domain: `auth.kleinekuehe.de`
3. Cloudflare erstellt automatisch den DNS-Record (CNAME wird verwaltet)
4. Warten bis DNS propagiert: `dig auth.kleinekuehe.de +short`

## 6. Workers.dev Preview deaktivieren (optional)

Um die `*.workers.dev` URL zu deaktivieren (enthält Account-Namen):

1. Worker → Settings → Domains & Routes
2. `pvdach-token-auth.<account>.workers.dev` → **Disable**

---

## Token ändern

1. Worker → Settings → Variables and Secrets → **Edit**
2. `VALID_TOKENS` → neuen Wert eingeben
3. **Deploy**

Neues Token generieren:
```bash
openssl rand -base64 32
```

Mehrere Tokens gleichzeitig (komma-separiert):
```
token1,token2,token3
```

---

## Credentials-Datei

Lokal gesichert in `~/cloudflare/.env` (chmod 600):

```
CF_ACCESS_CLIENT_ID=<client-id>.access
CF_ACCESS_CLIENT_SECRET=<secret>
TARGET_URL=https://pvdach.kleinekuehe.de
VALID_TOKENS=<token>
WORKER_URL=https://auth.kleinekuehe.de
```

---

## Troubleshooting

| Problem | Ursache | Lösung |
|---|---|---|
| 302 Redirect nach Login | Access Policy steht auf "Allow" statt "Service Auth" | Policy Action ändern (Schritt 2) |
| 530 / Error 1033 | Cloudflare Tunnel zum Origin ist down | Tunnel/Dienst auf Origin starten |
| Token wird abgelehnt | VALID_TOKENS Variable nicht aktuell | Worker Settings prüfen (Schritt 4) |
| DNS löst nicht auf | Custom Domain noch nicht aktiv | Warten oder manuell CNAME prüfen |
| Login-Seite cached | Browser zeigt alte Version | Ctrl+Shift+R oder Inkognito |
