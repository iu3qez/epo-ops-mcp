# PRD — MCP server EPO OPS per il monitoraggio brevettuale conciario

**Versione** 1.3 · 06.12.2026 — §5.1 corretta sulla retrocompatibilità fra revisioni; §10.1 riscritta sulle opzioni realmente disponibili nella finestra connettore (Request headers è in beta e non accessibile)
**Destinatario** Claude Code
**Stato** da implementare
**Repo proposto** `iu3qez/epo-ops-mcp`

> Requisiti integrati dal brainstorm del 06.12.2026: vedi `docs/brainstorms/2026-12-06-epo-ops-mcp-requirements.md`
> (cursore + budget di tempo, abstract opzionali, watch a lista). Dove i due documenti divergono, prevale il brainstorm.

---

## 0. In una riga

Un server MCP self-hosted che incapsula le credenziali EPO OPS e la logica di raccolta già tarata sul campo, ed espone quattro tool di ricerca brevettuale a un task Claude schedulato che gira in un container effimero senza accesso a segreti.

---

## 1. Contesto e problema

Esiste un task Claude schedulato mensile che produce un report sui brevetti conciari cinesi (artifact "Brevetti Conciari Cina", cinque edizioni pubblicate). La raccolta dati è passata per tre fonti:

- **Edizioni 0–1**: PATENTSCOPE via URL stateless. Funzionava.
- **Edizione 2**: PATENTSCOPE risponde 403 su ogni query. Raccolta saltata.
- **Edizioni 3–4**: migrazione a **EPO OPS** (API REST, OAuth2). Migliore sotto ogni profilo: ritardo di caricamento ~1 settimana invece di 3, nessun giorno di pubblicazione mancante, campo esplicito per il tipo di documento, ricerca per depositante e inventore funzionante.
- **Edizione 5** (dicembre 2026): **raccolta impossibile**. PATENTSCOPE è esclusa per i suoi Terms of Use (§2.1 vieta query automatiche e scraping) e comunque risponde 403; OPS risponde 403 perché **le credenziali OAuth2 non sono presenti nel container del run**.

**Il problema da risolvere è esclusivamente quello delle credenziali e della logica di raccolta**, non dell'analisi. Un run schedulato parte da un container cloud pulito: nessun bridge verso la macchina dell'utente, nessun secret store scrivibile dalla sessione, e l'ispezione delle variabili d'ambiente è bloccata dal classificatore di sicurezza dell'ambiente. Le credenziali devono quindi vivere dietro un servizio che raggiunge l'**account**, non la sessione.

Verifica empirica già fatta: nel run del 05.12.2026 erano connessi gli altri MCP server self-hosted dell'utente. Un MCP aggiuntivo sarebbe stato raggiungibile allo stesso modo.

---

## 2. Obiettivi

1. Le credenziali OPS non transitano mai per il prompt del task, per il contesto del modello, né per il container del run.
2. Il token OAuth2 (validità 20 minuti) si rinnova da solo lato server, in modo trasparente al chiamante.
3. La logica deterministica di raccolta — bisezione della finestra temporale, throttling adattivo, filtro sul tipo di documento — vive nel server e **non viene riscritta da un LLM a ogni esecuzione**.
4. L'output è JSON strutturato, direttamente consumabile dal task senza parsing XML lato modello.
5. Il consumo resta ampiamente entro il fair use OPS (tetto 4 GB/settimana; l'edizione 4 ha consumato ~7 MB per un bimestre completo).

## 3. Non obiettivi

- **Nessuna analisi di compliance, traduzione o classificazione tematica.** Il server restituisce record grezzi normalizzati; l'interpretazione resta nel task.
- Nessuna persistenza storica o database dei documenti: la deduplicazione fra edizioni resta responsabilità del task, che legge l'artifact esistente.
- Nessun accesso a rivendicazioni o descrizione: OPS espone bibliografia e abstract, e tanto basta. Non implementare fallback verso Google Patents o Espacenet.
- Nessun supporto a collezioni diverse da CN in fase 1 (ma il parametro `country` resta esposto, vedi §7).
- Nessuna UI.

---

## 4. Vincoli

| Vincolo | Implicazione |
|---|---|
| Il client è un task Claude schedulato, non interattivo | Nessuna conferma umana possibile a runtime: il server non deve mai richiedere input |
| Container del run effimero e senza segreti | Tutto lo stato di auth sta nel server |
| Token OPS valido 20 minuti | Refresh automatico, con margine di sicurezza |
| OPS applica throttling dinamico | La pausa fra richieste va ricalcolata a ogni risposta, non fissata a priori |
| Paginazione OPS: max 100 record per richiesta, ~2.000 risultati per query | Serve bisezione della finestra temporale, non troncamento silenzioso |
| Il server dev'essere raggiungibile da claude.ai come connettore | Transport HTTP, esposto pubblicamente, con autenticazione propria (vedi §10) |
| Ambiente di deploy: host self-hosted, Docker, Traefik | Stack coerente con il resto dell'infrastruttura self-hosted dell'utente |

---

## 5. Architettura

```
┌──────────────────────────┐
│ Task Claude schedulato   │   container cloud effimero, nessun segreto
└───────────┬──────────────┘
            │ MCP over HTTP (streamable), auth bearer
┌───────────▼──────────────┐
│ epo-ops-mcp (self-host)  │
│  · token cache + refresh │   ← OPS_CONSUMER_KEY / OPS_CONSUMER_SECRET
│  · throttle controller   │      mai esposti al chiamante
│  · window bisection      │
│  · kind filter           │
│  · XML → JSON normalizer │
└───────────┬──────────────┘
            │ HTTPS, Bearer token (20 min)
┌───────────▼──────────────┐
│ ops.epo.org/3.2          │
└──────────────────────────┘
```

Stack proposto: **Python 3.12 + FastMCP + httpx**, immagine Docker singola, nessun database. Lo stato è in memoria (token + finestra di throttling); un riavvio costa una ri-autenticazione, che è accettabile.

### 5.1 Revisione di protocollo e SDK

**Verificato il 06.12.2026.** La revisione corrente della spec MCP è **2026-07-28** (la precedente era 2025-11-25), e rispetto alle versioni su cui è stato costruito l'ecosistema del 2025 è una rottura sostanziale:

- **Protocollo stateless.** Rimossi l'handshake `initialize`/`notifications/initialized` e le sessioni di protocollo, incluso l'header `Mcp-Session-Id`. Ogni richiesta porta la propria versione di protocollo e le capability del client in `_meta` (`io.modelcontextprotocol/protocolVersion`, `io.modelcontextprotocol/clientCapabilities`).
- **`server/discover` è obbligatorio:** il server **MUST** implementarlo per annunciare versioni supportate, capability e identità.
- **HTTP+SSE è deprecato** sotto la nuova politica di ciclo di vita: solo **Streamable HTTP**. Rimossa anche la resumability dello stream (`Last-Event-ID`).
- Richiesti gli header **`Mcp-Method`** e **`Mcp-Name`** sulle POST Streamable HTTP.
- Deprecate le feature Roots, Sampling e Logging (finestra minima 12 mesi). Nessuna serve a questo server.

**Questo non rompe i server esistenti, e il punto va capito bene.** MCP è versionato e la revisione viene negoziata fra client e server: un server che parla 2025-06-18 o 2025-11-25 continua a essere pilotato a quella revisione da un client che la supporta. La spec 2026-07-28 contiene accomodamenti espliciti per i server più vecchi — `server/discover` è utilizzabile come *probe* di retrocompatibilità su STDIO, e i client **MUST** trattare come `"complete"` i risultati dei server a protocollo precedente che omettono `resultType`. HTTP+SSE è **deprecato**, non rimosso, sotto una politica di ciclo di vita con finestra minima di dodici mesi. In breve: ciò che funziona oggi continua a funzionare.

**Conseguenza pratica per questo progetto, che è l'opposto di un allarme:** non implementare il transport a mano, usare l'SDK ufficiale o FastMCP, e **fissare la dipendenza solo dopo aver verificato quale revisione il connettore Claude negozia davvero** (§13.7). Il rischio concreto non è scrivere un server "vecchio": è pinnare la revisione più nuova e scoprire che il client ne negozia una precedente. In caso di dubbio, scegliere una versione di SDK che supporti più revisioni e lasciare che sia la negoziazione a decidere.

Il server non ha comunque bisogno di stato cross-call: tutti i tool di §7 sono richieste autonome. Resta quindi compatibile con il modello stateless senza handle server-minted da gestire, qualunque revisione venga negoziata.

---

## 6. Autenticazione OPS

Registrazione dell'app su `developer.epo.org` → **consumer key** e **consumer secret** (fatta dall'utente, fuori dallo scope del codice).

```
POST https://ops.epo.org/3.2/auth/accesstoken
Authorization: Basic base64(<key>:<secret>)
Content-Type: application/x-www-form-urlencoded

grant_type=client_credentials
```

Risposta: `access_token` con TTL di **1200 secondi**.

Richieste successive:

```
GET https://ops.epo.org/3.2/rest-services/published-data/search/biblio?q=<CQL>
Authorization: Bearer <access_token>
Accept: application/json
```

**Requisiti implementativi:**

- Cache del token in memoria con rinnovo a **TTL − 120 s**, e rinnovo forzato su `401`/`403` con *una sola* ritentativa per richiesta (evitare loop su credenziali errate).
- Le credenziali si leggono **solo** da variabili d'ambiente. Mai loggate, mai nei messaggi d'errore restituiti al client, mai in un tool di diagnostica.
- All'avvio, un `health check` che autentica e fallisce rumorosamente se le credenziali sono assenti o invalide: meglio un container che non parte di un server che risponde 403 una volta al mese.

---

## 7. Contratto dei tool MCP

Quattro tool. Firme e semantica sono il cuore di questo PRD: il task è stato progettato intorno a **cinque filoni di ricerca**, e questi tool devono coprirli tutti.

### 7.1 `ops_search_ipc`

Il filone portante: ricerca esaustiva per classificazione.

```jsonc
{
  "ipc": ["C14C", "C14B"],        // obbligatorio, OR fra i codici
  "date_from": "2026-10-01",       // data di pubblicazione, ISO
  "date_to":   "2026-11-30",
  "country":   "CN",               // default "CN"
  "kind":      ["A"],              // default ["A"] = sole invenzioni
  "max_results": 2000              // guardrail, default 2000
}
```

### 7.2 `ops_search_fulltext`

Il filone ad alto recall. Intercetta i documenti conciari depositati fuori dalla classe C14 — che il filone 1 perde **tutti**.

```jsonc
{
  "text": "leather",               // obbligatorio, campo txt= di OPS
  "ipc": ["C09D","C08G","C08L","C08J","C11D","D06N","D06P","C02F"], // opzionale, restringe
  "date_from": "2026-10-01",
  "date_to":   "2026-11-30",
  "country":   "CN",
  "kind":      ["A"]
}
```

### 7.3 `ops_search_applicant` e 7.4 `ops_search_inventor`

Il quinto filone, il *watch* per nome. **Non è un controllo accessorio**: nell'edizione 4 ha recuperato da solo due documenti che i filoni per classe e full text avevano perso, uno dei quali era il documento più rilevante del periodo. Recall misurato dei filoni principali contro il watch: **96%**.

```jsonc
{
  "name": "陕西科技大学",          // obbligatorio, in caratteri originali
  "date_from": "2026-10-01",
  "date_to":   "2026-11-30",
  "kind":      ["A"]
}
```

### Output comune a tutti e quattro

Risposta JSON con metadati di raccolta espliciti — il task deve poter dichiarare nel report cosa è stato raccolto e cosa no:

```jsonc
{
  "query": "(ic = C14C or ic = C14B) and pd within \"20261001 20261130\" and pn = CN",
  "total_hits_raw": 154,          // conteggio dichiarato da OPS, prima del filtro kind
  "returned": 71,
  "filtered_out": { "U": 78, "S": 5 },
  "windows_used": 4,              // numero di sotto-finestre dopo bisezione
  "truncated": false,             // true se si è colpito max_results
  "records": [
    {
      "publication_number": "CN123456789A",
      "kind": "A",
      "publication_date": "2026-10-23",
      "application_number": "202610980713",
      "application_date": "2026-07-02",
      "title": "一种...",          // lingua originale, vedi §9
      "title_lang": "zh",
      "abstract": "本发明公开了...",
      "abstract_lang": "zh",
      "applicants": ["陕西科技大学"],
      "inventors": ["石文娇", "马兴元"],
      "ipc": ["D06N3/00", "D06N3/14"],
      "ipc_main": "D06N3/00"
    }
  ],
  "warnings": []                   // es. "finestra 12-14.10 ha restituito 0 record"
}
```

**`truncated` e `warnings` non sono decorativi.** Il report dichiara esplicitamente la copertura; un troncamento silenzioso produrrebbe un'edizione che afferma una completezza che non ha. È successo nell'edizione 1 (quattro documenti persi per paginazione non accessibile) ed è stato dichiarato come limite. Qui va reso impossibile.

---

## 8. Logica interna

### 8.1 Bisezione della finestra temporale

OPS non serve oltre ~2.000 risultati per query e pagina a 100 record per richiesta.

```
raccogli(finestra):
    n = conteggio_dichiarato(finestra)
    se n == 0:                      → []
    se n > SOGLIA (default 1900):
        se finestra è di 1 giorno   → warning "giorno singolo oltre soglia", pagina quanto possibile, truncated=true
        altrimenti                  → dividi a metà, ricorri su entrambe, concatena
    altrimenti:
        pagina a 100 per volta fino a n
```

La bisezione è su **data di pubblicazione**. In Cina le pubblicazioni sono concentrate in 2–3 giorni a settimana, quindi la bisezione per date converge in fretta e in modo sbilanciato: va bene, non ottimizzare.

### 8.2 Throttling adattivo

Ogni risposta OPS porta l'header **`X-Throttling-Control`**. Durante la raccolta dell'edizione 4 il servizio è passato da `busy` con 15 ricerche/minuto a `overloaded` con 5, e a stato giallo, **nel corso della stessa sessione**: una pausa fissa non è sufficiente.

Requisiti:
- Parsare l'header a ogni risposta ed estrarre il rate consentito per il servizio `search`.
- Ricalcolare la pausa fra richieste da quel valore, con un margine del 20%.
- Su `429` o `403` da throttling: backoff esponenziale con jitter, massimo 5 tentativi, poi fallire con un errore esplicito **che il task possa riportare nel report**.
- Nessuna richiesta concorrente: una sola connessione in volo. La raccolta dura minuti, non è un problema.

### 8.3 Filtro sul tipo di documento

Campo **`@kind`** del record OPS: `A` = domanda di invenzione, `U` = modello di utilità, `S` = disegno. Tenere solo ciò che il parametro `kind` richiede, default `["A"]`.

Il filtro non è marginale: nell'edizione 3 i modelli di utilità erano **60 su 102** nel filone per classe, e sono quasi sempre attrezzatura meccanica. Il conteggio degli scartati va restituito (`filtered_out`), non silenziato.

Controllo incrociato da implementare come assert interno: il numero di pubblicazione cinese che inizia per `1` è invenzione, per `2` modello di utilità, per `3` disegno. Se `@kind` e prima cifra divergono, emettere un warning e tenere il record con entrambi i valori esposti. Non scegliere arbitrariamente.

### 8.4 Comportamenti OPS rilevati sul campo — da non riscoprire

Queste sono osservazioni verificate nelle edizioni 3 e 4. Implementarle come vincoli, non come ipotesi da ritestare:

- **L'indice dei titoli non aggancia i documenti CN in nessuna lingua.** `ti=leather` dà 26 risultati mondiali e **0** aggiungendo `pn=CN`; `ti=皮革` dà 0; `ta=leather` dà 0. I documenti CN recenti portano in DOCDB il solo titolo in lingua originale, marcato `lang="ol"`, e l'indice non lo indicizza. **Non costruire ricerche sul campo titolo.**
- **Il campo `txt=` funziona** sui documenti CN: `txt=leather` dà ~1.392 risultati in un mese. Alto recall, bassa precisione — il rumore viene da settori estranei che citano la pelle di passaggio.
- **La ricerca per depositante funziona solo in caratteri originali.** `pa=xingye` dà 0; `pa="兴业皮革科技股份有限公司"` dà 6 documenti in un bimestre; `pa="陕西科技大学"` ne dà 206. Idem per l'inventore: `in="辜海彬"` risponde correttamente. DOCDB conserva per i CN il nome originale senza traslitterazione.
- **Gli abstract CN sono in cinese**, non tradotti. Il server non traduce (§3).

---

## 9. Normalizzazione dell'output

Il parsing è la parte noiosa e va fatta bene una volta sola.

- Preferire `Accept: application/json` se OPS lo serve su `search/biblio`; altrimenti parsare l'XML OPS (namespace `ops` ed `exchange`) e normalizzare. **Da verificare in fase di implementazione** (§13).
- Un documento può avere più titoli e più abstract in lingue diverse: restituire quello in lingua originale con il suo tag `lang`, e se esiste una versione `en` restituirla in un campo separato `title_en` / `abstract_en` anziché sostituirla.
- IPC: restituire la lista completa normalizzata nel formato compatto (`D06N3/00`, senza spazi interni) **e** il codice principale separatamente.
- Numero di pubblicazione: formato `CC` + numero + `kind` (es. `CN122942339A`), costruito dai campi `country`, `doc-number`, `kind`. Non inventare lo zero-padding.
- Date: ISO `YYYY-MM-DD` in uscita, anche se OPS le serve come `YYYYMMDD`.
- Campi assenti → `null`, mai stringa vuota, mai omessi dallo schema.

---

## 10. Configurazione e deploy

**Variabili d'ambiente:**

```
OPS_CONSUMER_KEY=...
OPS_CONSUMER_SECRET=...
MCP_PATH_TOKEN=...           # segmento di path segreto (vedi §10.1, opzione 1)
MCP_AUTH_HEADER_TOKEN=...    # opzionale: bearer, se la beta Request headers diventa disponibile
OPS_THROTTLE_MARGIN=0.2      # opzionale
OPS_BISECT_THRESHOLD=1900    # opzionale
LOG_LEVEL=INFO
```

**Deploy:** container Docker self-hosted, dietro Traefik, hostname dedicato (es. `epo-ops-mcp.example.org`). Transport MCP **streamable HTTP**.

### 10.1 Autenticazione del connettore — verificata il 06.12.2026

**Il vincolo vero non è la spec MCP: è cosa espone la finestra "Aggiungi connettore custom" di questo account.**

La documentazione è esplicita su due punti che cambiano il progetto:

- *"The layout of the **Add custom connector** dialog varies by organization."* Alcune varianti mostrano nome, URL e **Advanced settings** su una schermata sola; altre sono a due passi.
- L'autenticazione tramite **Request headers** — cioè API key e bearer statico — è *"in **beta** and available to a **limited set of organizations**. If you don't see the **Request headers** section in the **Add custom connector** dialog, your organization doesn't have access yet."*

**Stato rilevato su questo account: la finestra chiede solo l'URL.** La sezione Request headers non è disponibile. **Il progetto non va quindi disegnato su di essa.**

#### Opzioni effettivamente percorribili, in ordine

**1. Token nel path dell'URL, con autenticazione "No sign-in". Raccomandata per la fase 1.**
La finestra accetta un URL e quello si può costruire:

```
https://epo-ops-mcp.example.org/mcp/<segmento-casuale-32-byte>
```

Il server valida il segmento di path come fosse un bearer e risponde 404 — non 401 — a qualunque altro path, per non confermare l'esistenza dell'endpoint. Funziona oggi, senza feature in beta e senza authorization server.

*Compromesso, da accettare consapevolmente:* un segreto nell'URL finisce nei log di accesso e nelle tracce dei proxy. Mitigazioni: disattivare il logging del path su Traefik e sul server, ruotare il token rimuovendo e ri-aggiungendo il connettore, e tenere presente il perimetro reale del danno — quel token sblocca esclusivamente ricerche su dati brevettuali pubblici, con un rate limitato a monte da OPS. Non è una credenziale che protegge dati riservati.

**2. Restrizione per IP su Traefik, come difesa in profondità.**
Il server deve essere raggiungibile dagli intervalli IP di Anthropic sulla **porta HTTPS standard 443**. Limitare l'accesso a quegli intervalli non è autenticazione dell'identità del chiamante, ma riduce drasticamente la superficie se il token nel path trapelasse. Da combinare con la 1, non da usare da sola.

**3. OAuth, se si vuole fare la cosa formalmente corretta.**
Anche la variante ridotta della finestra espone di norma `client ID` e `secret` OAuth sotto **Advanced settings**. Significa implementare il server come resource server OAuth 2.1 — **RFC 9728** (Protected Resource Metadata), **RFC 8707** (resource indicators), validazione `iss` per **RFC 9207** — più un authorization server. Sproporzionato per un servizio mono-utente che espone ricerche su dati pubblici, ma è la strada se il requisito dovesse cambiare. Da sapere: la registrazione dinamica (**DCR, RFC 7591**) è **deprecata** dalla revisione 2026-07-28 a favore dei **Client ID Metadata Documents**, e resta solo per retrocompatibilità.

**4. Se e quando la beta Request headers arriva su questo account**, migrare a `Authorization: Bearer`. Tre dettagli che fanno perdere tempo se non si sanno: Claude invia il valore **esattamente come lo scrivi**, senza aggiungere prefissi — va digitato `Bearer ` con lo spazio; si possono configurare al massimo **quattro** header; i nomi di header non standard richiedono approvazione da parte di Anthropic. Su una connessione OAuth l'header `Authorization` non è configurabile, perché lo usa OAuth.

#### Dettagli operativi da non scoprire sul campo

- **Le impostazioni di autenticazione non sono modificabili dopo l'aggiunta** del connettore: per cambiarle si rimuove e si ri-aggiunge, e i membri devono riconnettersi. Vale anche per la rotazione del token nel path.
- **Un URL che termina in `/sse` seleziona il transport SSE legacy.** Terminare l'URL in `/mcp` (o nel segmento-token) e non toccare `Advanced > Transport` salvo indicazione contraria.
- Sui piani Free è ammesso **un solo** connettore custom; su Team/Enterprise lo aggiunge un Owner per l'organizzazione e poi ogni membro si connette.
- Se in futuro il server dovesse restare in rete privata invece che esposto da Traefik, esiste la strada degli **MCP tunnels**, non valutata qui.

**Un forward-auth basato su login browser (SSO) resta inadatto** in tutti gli scenari sopra: presuppone un flusso browser interattivo che un task non presidiato non esegue. Traefik si limita a TLS, routing ed eventuale filtro IP; l'autenticazione la fa il server.

## 11. Osservabilità

- Log strutturati (JSON) con: query CQL emessa, numero di finestre dopo bisezione, record grezzi, record restituiti, scartati per kind, pause applicate, stato di throttling osservato, durata totale.
- **Mai** loggare key, secret o access token. Redigere l'header `Authorization` in qualunque dump.
- Un tool MCP `ops_status` che restituisce: validità residua del token, ultimo stato di throttling osservato, versione del server. Utile al task per dichiarare nel report in che condizioni ha raccolto. **Non deve esporre le credenziali né loro prefissi.**

---

## 12. Test e criteri di accettazione

### Unit / integrazione

- Mock delle risposte OPS per: paginazione multipla, conteggio oltre soglia che forza bisezione, `X-Throttling-Control` che cambia stato a metà raccolta, `401` con refresh del token riuscito, `401` ripetuto con fallimento pulito, record con `@kind` incoerente rispetto alla prima cifra del numero.
- Verificare che credenziali e token non compaiano in nessun log né in nessun messaggio d'errore restituito al client: test esplicito, non ispezione a occhio.

### Accettazione contro dati reali noti

Queste finestre sono già state raccolte e i risultati sono documentati nell'artifact. Sono le fixture di regressione migliori disponibili.

| Caso | Attesa |
|---|---|
| `ops_search_ipc(["C14C","C14B"], 2026-09-01, 2026-10-31, "CN", ["A"])` | ~154 record grezzi dichiarati da OPS per la classe pura; i modelli di utilità vanno esclusi e contati |
| `ops_search_ipc(["C14C","C14B"], 2026-08-19, 2026-09-30, "CN")` | 102 documenti grezzi, di cui **60 modelli di utilità** → 42 invenzioni |
| `ops_search_applicant("陕西科技大学", 2026-09-01, 2026-10-31)` | **206** depositi complessivi nel bimestre |
| `ops_search_applicant("兴业皮革科技股份有限公司", 2026-09-01, 2026-10-31)` | **6** pubblicazioni |
| `ops_search_inventor("辜海彬", 2026-06-01, 2026-08-31)` | **14** documenti |
| `ops_search_inventor("辜海彬", 2026-09-01, 2026-10-31)` | **0** documenti (famiglia chiusa — il tool deve restituire lista vuota senza errori) |
| `ops_search_applicant("陕西科技大学", 2026-10-01, 2026-10-31)` | deve contenere **CN122942339A** (sintetico PU interamente acquoso) |
| `ops_search_fulltext("leather", ipc=[...], 2026-10-01, 2026-10-31)` | **non** deve contenere CN122942339A — quel documento usa 合成革/人造革 e non 皮革, ed è il motivo per cui il filone watch esiste |

L'ultimo caso è il più importante: se il full text lo agganciasse, significherebbe che il filtro è impostato male.

### Criterio di uscita

Il server è accettato quando una raccolta completa sul bimestre **01.09 – 31.10.2026**, eseguita con i quattro tool, restituisce un sovrainsieme dei 52 documenti dell'edizione 4, con `truncated: false` su tutti i filoni e consumo sotto i 50 MB.

---

## 13. Da verificare in implementazione

Punti su cui questo PRD **non** è autorevole e che vanno confermati sulla documentazione OPS 3.2 ufficiale (`developer.epo.org`, reference guide) prima di scrivere il client:

1. Se `published-data/search/biblio` serva `application/json` o solo XML, e quale sia lo schema esatto.
2. Se la paginazione si passi come header `X-OPS-Range`, come parametro `Range`, o entrambi — e il limite esatto per richiesta.
3. Il formato preciso dell'header `X-Throttling-Control` e dei suoi stati, e se il rate sia per servizio o globale.
4. La sintassi CQL esatta per l'intervallo di date (`pd within "YYYYMMDD YYYYMMDD"`) e per il campo `txt`.
5. Il tetto reale di risultati per query (il valore ~2.000 è un'osservazione empirica, non una specifica).
6. I limiti del piano gratuito e il comportamento al loro superamento.
7. **Quale revisione di protocollo MCP negozia effettivamente il connettore Claude** al momento dell'implementazione, e quale versione di SDK/FastMCP la supporta. Fissare la dipendenza solo dopo questo controllo (vedi §5.1).
8. Lo stato corrente dell'estensione **Client Credentials** in `modelcontextprotocol/ext-auth` — rilevato Draft, ma la verifica è passata per una copia memorizzata e va rifatta se si decide di percorrere quella strada.

Verificare **prima** di implementare, non dopo il primo 400.

---

## 14. Fase 2, fuori scope ora

- Cache su disco dei record già raccolti, per rendere i rerun a costo zero.
- Un tool `ops_family(publication_number)` per seguire le famiglie brevettuali — utile per la famiglia 辜海彬 e per capire se un deposito cinese ha estensioni europee.
- Esposizione di altre collezioni nazionali.
- Un tool di export diretto in JSON-lines su file, se il volume dovesse crescere oltre ciò che è comodo passare nel contesto.

---

## 15. Dopo il rilascio: cosa cambia nel task schedulato

Non fa parte di questo repo, ma è la ragione per cui esiste. Il prompt del task va riscritto:

- Rimuovere l'intero impianto PATENTSCOPE (separatore `+`, finestre `DP:`, note sul 403 da URL lunghe, identificativo interno `CN48xxxxxxx`). Archiviarlo, non cancellarlo.
- Sostituirlo con l'invocazione dei quattro tool, finestra per finestra.
- Mantenere nel prompt ciò che resta giudizio e non meccanica: i token cinesi dei filoni tematici, l'avvertenza sui falsi positivi di 无铬 e 皮基, il filtro di contesto conciario, i depositanti della watchlist.
- Il task continua a dichiarare nel report `truncated`, `warnings` e `windows_used`: la trasparenza sulla copertura è una caratteristica del prodotto, non un dettaglio tecnico.
