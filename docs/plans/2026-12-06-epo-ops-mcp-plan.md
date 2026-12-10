---
date: 2026-12-06
topic: epo-ops-mcp
inputs:
  - docs/PRD.md (v1.3)
  - docs/brainstorms/2026-12-06-epo-ops-mcp-requirements.md
status: piano pronto per l'implementazione
---

# epo-ops-mcp — piano di implementazione

## 1. Decisioni di architettura

| # | Decisione | Perché |
|---|---|---|
| A1 | **Deploy come server stdio dietro l'istanza `mcp-proxy` esistente**, non come container a sé. URL del connettore: `https://<DOMAIN di mcp-proxy>/servers/epo-ops/mcp` | OAuth 2.1, TLS e Traefik ci sono già e sono collaudati: altri connettori che passano da lì erano raggiungibili nel run schedulato del 05.12. Sostituisce PRD §10.1 per intero, e cade anche `MCP_PATH_TOKEN` |
| A2 | **`fastmcp>=4.2,<5`** (4.2.7 al 06.12), in un **venv dedicato** nell'immagine di mcp-proxy (`/opt/epo-ops-mcp`) | FastMCP 4 negozia sia la revisione 2026-07-28 sia le precedenti. mcp-proxy gira con `mcp` 1.30 (revisione ≤ 2025-11-25) nel venv `/app/.venv`: condividerlo creerebbe un conflitto di dipendenze |
| A3 | **Il trasporto si sceglie a runtime** (`EPO_TRANSPORT=stdio` di default, `http` opzionale con un auth provider OAuth di FastMCP) | Se mcp-proxy diventasse un problema, il passaggio a un container autonomo è una variabile d'ambiente, non una riscrittura |
| A4 | **Budget per chiamata: `OPS_CALL_BUDGET_S=45`** | claude.ai: 240 s per chiamata tool. Claude Code (dove girano i task schedulati in cloud): 60 s al primo byte sulle connessioni HTTP. 45 s resta sotto entrambi i limiti con margine |
| A5 | **Pagina limitata in caratteri: `OPS_PAGE_MAX_CHARS=30000`**, non in numero di record | Claude Code salva su file i risultati oltre 50k caratteri e ha un tetto di 25k token; claude.ai di circa 150k caratteri. Un limite in caratteri resta valido sia con sia senza abstract |
| A6 | **Il risultato del tool è testo JSON**, senza `outputSchema` / `structuredContent` (`output_schema=None`) | Non è documentato se claude.ai passi `structuredContent` al modello. Mandarlo insieme al testo raddoppierebbe la dimensione verso i tetti di A5 |
| A7 | **Ricerche con POST** `published-data/search/biblio` (body `q=<CQL>`) e header `X-OPS-Range` | La guida indica l'header come meccanismo ufficiale (il parametro `Range` è "per test"). Il POST evita URL lunghi con caratteri CJK codificati |
| A8 | **Nessuna chiamata di rete all'avvio** | mcp-proxy non isola i server figli: uno che fallisce l'inizializzazione abbatte anche gli altri server dello stesso proxy. Sostituisce R2 del brainstorm (vedi §2) |

## 2. Correzioni al PRD e al brainstorm emerse dalla ricerca

Fonti: OPS v3.2 Reference Guide **v1.3.21 (01.12.2026)**, OpenAPI `ops.yaml`, Fair use charter; documentazione MCP 2026-07-28, connettori claude.ai e Claude Code. Copie locali della guida e di campioni di risposta OPS di terze parti stanno in `.research/` (ignorata da git: licenze non redistribuibili). Le fixture versionate saranno risposte CN catturate dal probe della fase 1.

| Punto | PRD/brainstorm diceva | Fatto verificato | Impatto |
|---|---|---|---|
| Token scaduto/invalido | refresh su 401/403 | Il token invalido risponde **400** `invalid_access_token`; credenziali errate su `/auth/accesstoken` danno **401** `ClientId is Invalid` | Refresh su 400 `invalid_access_token` o 401, una sola volta |
| 403 | "da throttling" | Il 403 ha più significati: `CLIENT.RobotDetected` = throttling; `X-Rejection-Reason` presente = quota esaurita o richiesta anonima; altro = blocco | Classificatore dedicato (§4, `errors.py`). Riprovare solo su RobotDetected |
| 429 | backoff su 429 | **Non documentato** in OPS | Tenerlo come caso di riserva, non come caso principale |
| Throttling | rate dall'header | Formato: `stato (search=colore:N, …)`, dove N = richieste per finestra di 60 s; nero = `:0` + `Retry-After` **in millisecondi**; ogni istanza OPS riporta il proprio stato | Usare il valore più restrittivo visto di recente |
| Paginazione | ~2000 empirico | **Documentato**: massimo 100 per richiesta, 2000 per query | Soglia di bisezione 1900 confermata |
| 503 `SERVER.LimitedServerResources` | — | "richiedere in blocchi più piccoli" | Ridurre il range 100 → 50 → 25 |
| Termini CQL | — | **Massimo 20 termini per query** (forum EPO; non è nella guida) | Spezzare in blocchi sia la lista dei nomi sia la lista IPC; su 413, dimezzare i blocchi |
| Filtro kind in CQL | — | **Non esiste un indice kind** | Filtro lato client, come da PRD |
| `pd within` | inclusivo? | **Inclusivo**, separatore spazio o virgola | Conferma R3 (metà senza sovrapposizione) |
| Abstract | — | `search/biblio` li **include già**. Nel JSON l'abstract è un fratello di `bibliographic-data`, non un figlio | La cache di D2 riceve gli abstract senza chiamate in più |
| JSON | da verificare | Supportato (convenzione **BadgerFish**: `@attr`, `$` per il testo). Un elemento singolo è un oggetto, non un array. **Gli errori arrivano sempre in XML** | Funzione `as_list()` ovunque; parser degli errori in XML |
| IPC | — | Il testo `classification-ipcr` è a larghezza fissa (`"D06N   3/   00   …"`) | Parser dedicato e test |
| Quota | — | Header `X-IndividualQuotaPerHour-Used`, `X-RegisteredQuotaPerWeek-Used`. 4 GB/settimana gratuiti (lun–dom, GMT), ~450 MB/h | Esposta in `ops_status` (R1), insieme ai byte contati localmente |
| R2 del brainstorm | uscire se le credenziali sono invalide | Con mcp-proxy uscire significa abbattere altri quattro server | **R2 sostituito**: avvio sempre pulito. Le credenziali errate arrivano come errore strutturato dai tool e come `credentials_ok: false` in `ops_status`. Le variabili d'ambiente *mancanti* restano un errore fatale, ma nell'`entrypoint.sh` di mcp-proxy, al deploy, come per gli altri server |

## 3. Contratto dei tool (sintesi definitiva)

Il PRD §7 vale con le modifiche D1–D3 del brainstorm. In concreto:

- **`ops_search_ipc`**: `ipc[]`, `date_from`, `date_to`, `country="CN"`, `kind=["A"]`, `max_results=2000`, `include_abstract=false`, `cursor`.
- **`ops_search_fulltext`**: `text`, `ipc[]?`, date, `country`, `kind`, `include_abstract`, `cursor`.
- **`ops_search_applicant`** / **`ops_search_inventor`**: `names[]`, date, `country="CN"`, `kind`, `include_abstract`, `cursor`.
- **`ops_status`**: validità residua del token, `credentials_ok` (true/false/unknown; nessuna chiamata finché non ne serve una), ultimo `X-Throttling-Control` grezzo e interpretato, header di quota, byte ricevuti dall'avvio, voci in cache, versione.

Envelope di risposta comune:

```jsonc
{
  "query": "...",               // CQL della prima sotto-query
  "complete": false,
  "next_cursor": "eyJ...",      // null quando complete=true
  "total_hits_raw": 154,         // cumulativo
  "returned": 40,                // record in questa pagina
  "returned_total": 120,         // cumulativo
  "filtered_out": {"U": 78},     // cumulativo
  "windows_used": 4,             // cumulativo
  "truncated": false,
  "abstracts_included": false,
  "hits_per_name": {...},        // solo per applicant/inventor
  "records": [...],
  "warnings": [...],             // cumulativo, max 50 voci + contatore delle omesse
  "error": null                  // {code, message, retryable}: con next_cursor valorizzato si può riprendere
}
```

Un errore a metà raccolta, per esempio throttling persistente, **non perde il lavoro fatto**: la risposta contiene l'errore *e* un cursore per riprendere dal punto in cui si è fermata.

## 4. Struttura del repo

```
epo-ops-mcp/                       (questa cartella, repo GitHub iu3qez/epo-ops-mcp)
├─ pyproject.toml                  uv + hatchling, entry point `epo-ops-mcp`
├─ src/epo_ops_mcp/
│  ├─ config.py      impostazioni da env (pydantic-settings), default di A4/A5
│  ├─ logs.py        log JSON su **stderr**, filtro che oscura credenziali e token
│  ├─ errors.py      OpsError e sottotipi; classificatore di 400/401/403/413/503
│  ├─ auth.py        TokenManager: cache, refresh a TTL−120 s, un solo retry
│  ├─ throttle.py    parser di X-Throttling-Control; pausa = 60/N·(1+margine); Retry-After
│  ├─ client.py      OpsClient.search(cql, begin, end): auth, throttle, retry, conteggio byte
│  ├─ cql.py         costruzione query, conteggio termini, blocchi OR (≤ OPS_MAX_TERMS)
│  ├─ normalize.py   BadgerFish → Record (PRD §9), as_list, parser IPC, controllo kind/cifra
│  ├─ collector.py   macchina a stati: blocchi → finestre → bisezione → pagine; filtro kind;
│  │                 budget di tempo e caratteri; dedup tra blocchi senza stato
│  ├─ cursor.py      stato ⇄ base64url(JSON) firmato HMAC-SHA256 (EPO_CURSOR_SECRET)
│  ├─ cache.py       LRU con TTL (1 h) dei record completi, chiave = hash dei parametri normalizzati
│  └─ server.py      FastMCP: 5 tool, main() sceglie il trasporto (A3)
├─ tests/            pytest + pytest-asyncio + httpx.MockTransport
│  └─ fixtures/      risposte OPS reali (dai probe) + edition4.json (R4)
├─ scripts/
│  ├─ probe.py       verifiche live §6 (richiedono le credenziali OPS)
│  └─ acceptance.py  casi PRD §12 contro OPS reale; produce un report
└─ .github/workflows/ci.yml   ruff + pytest (solo mock, nessuna credenziale)
```

### Come funzionano il cursore e il collector

Lo stato serializzato nel cursore è:

- i parametri normalizzati della chiamata;
- l'indice del blocco OR corrente;
- la coda delle finestre `[from, to]` ancora da visitare;
- l'offset OPS nella finestra corrente;
- quanti record del buffer corrente sono già stati emessi;
- i metadati cumulativi.

Alla ripresa, il collector cerca prima i record in cache. Se non ci sono (dopo un riavvio o allo scadere del TTL), rilegge da OPS la pagina all'offset salvato e salta i record già emessi. Nessuno stato server è obbligatorio.

**Dedup tra blocchi senza stato:** `matched_names` si calcola contro *tutti* i nomi richiesti, non solo quelli del blocco. Nel blocco k un record viene scartato se combacia con un nome di un blocco precedente, perché è già stato emesso lì. Il caso peggiore è un duplicato, mai una perdita. Lo stesso meccanismo vale per le liste IPC spezzate.

**Progresso garantito:** ogni chiamata fa almeno una richiesta OPS. Fa eccezione solo il caso `Retry-After` > budget: allora la risposta contiene `records: []`, un warning esplicito e lo stesso cursore.

## 5. Fasi di implementazione

Ogni fase = un commit, TDD: prima i test sui mock, poi il codice.

**Fase 0 — bootstrap.**
- `git init`, `uv init`, ruff, pytest.
- `gh repo create iu3qez/epo-ops-mcp`, con la visibilità da decidere (§7).
- CI su GitHub Actions.
- Documentazione in `docs/`; materiale di riferimento non redistribuibile in `.research/` (gitignored).

**Fase 1 — probe live** (in parallelo alla 2–3; serve la registrazione su developer.epo.org).
`scripts/probe.py`: uno script httpx autonomo, che non usa il pacchetto. Verifica:
1. la forma JSON reale di `search/biblio` per un documento CN. Le risposte vengono salvate come fixture;
2. se `ic=C14C` aggancia tutti i gruppi sotto la sottoclasse (confronto con `ic=C14C3/00`);
3. **quanti termini conta un nome cinese tra virgolette**, verso il limite di 20 (prove con 5, 10, 15 nomi);
4. l'header contro il parametro `Range` in POST;
5. come si riconosce l'IPC principale (`@sequence=1`? indicatore nel testo a larghezza fissa?);
6. l'unità di misura degli header di quota.

I risultati vanno nel README e diventano i default di `config.py`.

**Fase 2 — fondamenta.**
`config.py`, `logs.py` con il test di oscuramento richiesto da PRD §12: chiave, secret e token iniettati in log, eccezioni ed errori restituiti, con asserzione che non compaiano da nessuna parte. Poi `errors.py`, con il classificatore testato su corpi XML reali.

**Fase 3 — `auth.py`, `throttle.py`, `client.py`.**
Test:
- token: refresh in anticipo; 400 `invalid_access_token` → un refresh e un retry; credenziali errate → `OpsAuthError` senza loop;
- throttling: parser su tutti gli stati e i colori; cambio di stato a metà sequenza; nero con `Retry-After` in ms; RobotDetected → backoff esponenziale con jitter, massimo 5 tentativi;
- range: 503 LimitedServerResources → range dimezzato;
- quota: 403 con `X-Rejection-Reason` → errore immediato e non ritentabile;
- concorrenza: una sola richiesta in volo, tramite `asyncio.Lock`.

**Fase 4 — `cql.py` e `normalize.py`.**
Test:
- quoting dei nomi CJK; blocchi ≤ `OPS_MAX_TERMS`;
- `as_list`; IPC a larghezza fissa → `D06N3/00`;
- numero di pubblicazione senza zero-padding inventato; date ISO;
- titolo e abstract `ol` più `en` separati; campi assenti → `null`;
- incoerenza tra kind e prima cifra → warning, con entrambi i valori esposti.

**Fase 5 — `collector.py`, `cursor.py`, `cache.py`.**
Test, nell'ordine dei rischi:
1. bisezione senza sovrapposizioni (R3), compresa la finestra di un giorno sopra soglia → `truncated` più warning;
2. paginazione multipla;
3. budget di tempo con un orologio finto e budget di caratteri;
4. il cursore riprende in modo identico **con e senza cache**: il risultato concatenato è lo stesso;
5. cursore manomesso → errore;
6. dedup tra blocchi;
7. `filtered_out` corretto;
8. 辜海彬 a 0 risultati → `hits_per_name` vale `{…: 0}`, nessun errore;
9. il flag `include_abstract` su una query già in cache non genera chiamate OPS.

**Fase 6 — `server.py`.**
Cinque tool con FastMCP, `output_schema=None`.
- Test in-memory con `fastmcp.Client`.
- **Smoke test stdio con un client `mcp` 1.x**: un gruppo di dipendenze di test separato, per riprodurre la negoziazione che farà mcp-proxy.
- Test che **nessun byte vada su stdout** fuori dal protocollo.

**Fase 7 — integrazione in mcp-proxy** (commit nel repo `mcp-proxy`, sul suo branch).
- `Dockerfile`: aggiungere il venv `/opt/epo-ops-mcp`, installato con pip da `https://github.com/iu3qez/epo-ops-mcp/archive/<SHA>.tar.gz` con build-arg `EPO_OPS_MCP_REF` pinnato a un commit. Rischio: wheel musl/aarch64 di `pydantic-core` e `cryptography`. Se mancano, uno stage di build dedicato.
- `servers.json`: `"epo-ops": {"command": "/opt/epo-ops-mcp/bin/epo-ops-mcp"}`.
- `entrypoint.sh`:
  - errore fatale se mancano `OPS_CONSUMER_KEY`, `OPS_CONSUMER_SECRET` o `EPO_CURSOR_SECRET`;
  - iniettarle nel blocco `env` del solo server `epo-ops` (i figli non ereditano l'env del container);
  - **mai negli `args`**: mcp-proxy logga le command line.
- `docker-compose.yml`, `.env.example`, README, CLAUDE.md.
- Prima del rebuild: controllare che tutti i backend degli altri server siano raggiungibili (gotcha documentato in mcp-proxy).

**Fase 8 — accettazione.**
- `scripts/acceptance.py` sui casi di PRD §12, attraverso l'endpoint vero di mcp-proxy oppure direttamente in stdio.
- Raccolta completa del bimestre 01.09–31.10.2026, poi confronto con `tests/fixtures/edition4.json`, che deve risultare un sovrainsieme dei 52 documenti.
- Su ogni filone: `truncated: false` e consumo < 50 MB.
- Il caso negativo su CN122942339A è marcato come test sui dati (R5).

**Fase 9 — connettore e task.**
- Aggiungere il connettore `…/servers/epo-ops/mcp` su claude.ai.
- Un run di prova del task schedulato con una sola chiamata `ops_status`.
- Riscrivere il prompt del task (PRD §15, più le due regole del brainstorm: ciclo sul cursore e abstract su richiesta). Fuori da questo repo.

## 6. Verifiche ancora aperte

| # | Cosa | Come si chiude |
|---|---|---|
| V1 | Timeout reale del task schedulato (Claude Code cloud o limiti claude.ai?) | Fase 9: un tool di prova o `ops_status` con sleep configurabile in DEBUG. Se è più ampio, alzare `OPS_CALL_BUDGET_S` |
| V2 | Come OPS conta i termini dei nomi CJK | **Chiusa (probe 2026-12-09):** un nome tra virgolette vale un termine e il limite di ~20 non esiste (accettati 201 termini e 60 nomi). `OPS_MAX_TERMS` = 50 |
| V3 | Unità degli header di quota | **Chiusa:** byte di risposta cumulati (ora / settimana) |
| V5 | Se claude.ai invia un `progressToken` e se ne tiene conto | Non bloccante: il cursore rende il problema irrilevante. Si può aggiungere `ctx.report_progress` gratis |
| — | `ic` gerarchico, IPC principale, forma JSON reale | **Chiusa:** `ic=C14C` è gerarchico, `ic=X/00` è letterale (→ `X`); nessun flag di IPC principale (primo elencato). Dettagli nel README |
| — | mcp-proxy 0.15 contro risposte stdio da 30k caratteri e 45 s | Fase 7, smoke test attraverso il proxy |

V4 (dimensione del risultato) è chiusa da A5 e la revisione di protocollo da A2.

## 7. Cosa serve dall'utente

1. **Credenziali OPS** registrate su developer.epo.org. Bloccano le fasi 1 e 8, non le 2–6.
2. **Visibilità del repo GitHub.** Pubblico permette alla build di mcp-proxy di scaricare il tarball senza token. Privato richiede un token in build oppure `additional_contexts` in compose dalla cartella locale.
3. **Export dei 52 documenti dell'edizione 4** dall'artifact "Brevetti Conciari Cina" (R4). Blocca solo la fase 8.
4. Una finestra in cui fare il rebuild di mcp-proxy: gli altri server del proxy restano giù per qualche decina di secondi.

## 8. Rischi

- **Blast radius in mcp-proxy:** un bug all'avvio del nostro server abbatte gli altri connettori. Mitigazioni: A8, lo smoke test stdio della fase 6, e il test del container prima del deploy (`docker compose build` più avvio isolato, verificando `/status`).
- **Limite dei 20 termini non documentato:** se OPS conta i caratteri CJK come termini separati, i blocchi di nomi diventano piccoli e le chiamate aumentano. Il dimezzamento adattivo su 413 evita il blocco totale.
- **Ordine dei risultati OPS non garantito** tra la prima lettura e una ripresa senza cache: in teoria un record può essere saltato o duplicato. Mitigazioni: la cache con TTL di 1 h copre il caso normale; la ripresa senza cache emette un warning `resumed_without_cache`, che il task riporta nel report.
