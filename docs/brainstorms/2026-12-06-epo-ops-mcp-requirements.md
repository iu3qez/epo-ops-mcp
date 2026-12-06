---
date: 2026-12-06
topic: epo-ops-mcp
source: docs/PRD.md (v1.3)
status: requisiti pronti per la pianificazione
---

# epo-ops-mcp — requisiti dal brainstorm

Questo documento **non sostituisce il PRD** (`docs/PRD.md`, v1.3): ne corregge e completa i punti in cui il
contratto con il client era sottospecificato. Dove tace, vale il PRD.

## Problema in una riga

Il task mensile "Brevetti Conciari Cina" non può raccogliere dati perché le credenziali OPS non arrivano nel container
del run; serve un MCP server self-hosted che custodisca credenziali e logica di raccolta (PRD §1–2).

## Cosa il brainstorm ha cambiato rispetto al PRD

### D1 — Consegna incrementale con cursore e budget di tempo *(modifica §7, §8)*

**Problema.** Il PRD prevede che una chiamata restituisca l'intera raccolta. Due vincoli lo rendono impraticabile:

- **Volume.** Un record con abstract cinese costa ~300–500 token. `陕西科技大学` sul bimestre (206 doc) ≈ 80k token;
  `txt=leather` senza IPC sul bimestre (~2.800 doc) supera 1M. Non entra nel contesto del task.
- **Durata.** In stato `overloaded` (5 ricerche/min, osservato nell'edizione 4) 30 pagine richiedono 6+ minuti in una
  sola chiamata tool, contro un timeout del connettore claude.ai che non conosciamo.

**Decisione.** Ogni tool di ricerca:

- lavora al massimo `OPS_CALL_BUDGET_S` secondi (default da tarare, ordine dei 60 s) e restituisce al massimo
  `page_size` record (default 100);
- restituisce `next_cursor` (stringa opaca) finché la raccolta non è completa, `null` quando lo è;
- accetta `cursor` in ingresso: se presente, gli altri parametri sono ignorati (il cursore li contiene).

**Requisiti sul cursore.**

- **Autosufficiente.** Il cursore codifica parametri della query, stato della bisezione e offset. Se il server si è
  riavviato o la cache è scaduta, la raccolta riprende deterministicamente dal cursore. La cache in memoria è
  un'ottimizzazione, non una dipendenza: resta valido il modello stateless di PRD §5.1, e il non-obiettivo "nessuna
  persistenza" di §3 non è violato.
- **Cache in memoria** dei record già raccolti, chiave = hash dei parametri normalizzati, TTL ~1 h. In cache si tiene
  sempre il **record completo** (abstract inclusi), indipendentemente da `include_abstract`.
- **Firmato** (HMAC con un segreto del server), per non permettere a un cursore manipolato di generare query
  arbitrarie verso OPS.

**Metadati.** `total_hits_raw`, `filtered_out`, `windows_used`, `truncated`, `warnings` (PRD §7) sono **cumulativi**
e presenti su ogni pagina; si aggiunge `complete: bool`. Il task dichiara nel report solo i valori della pagina con
`complete: true`.

### D2 — Abstract opzionali, default `false` *(modifica §7)*

- Nuovo parametro `include_abstract: bool = false` su tutti e quattro i tool di ricerca.
- Con `false` i campi `abstract`, `abstract_lang`, `abstract_en` restano **nello schema con valore `null`** (PRD §9:
  mai omessi), più un flag a livello di risposta `abstracts_included: false`, così `null` non viene scambiato per
  "abstract assente in OPS".
- **Nessun quinto tool `ops_get_biblio`.** Il task che vuole gli abstract dei soli candidati rilancia la stessa query
  con `include_abstract: true`. Grazie alla cache di D1 (che tiene il record completo) non c'è un secondo giro su OPS
  finché il TTL non scade.

### D3 — Watch per nome a lista, con conteggi per nome *(modifica §7.3, §7.4)*

`ops_search_applicant` e `ops_search_inventor` accettano `names: string[]` (in caratteri originali, PRD §8.4) al posto
di `name`.

- Il server costruisce una query CQL in OR. Se supera la lunghezza massima ammessa da OPS (da verificare, vedi §V2),
  la divide in blocchi e unisce i risultati deduplicando per `publication_number`.
- L'output aggiunge:
  - `hits_per_name: { "<nome>": n }`, **sempre con tutti i nomi richiesti**, anche quelli a 0. È il caso 辜海彬
    sul bimestre 09–10: lista vuota, nessun errore, `0` dichiarato esplicitamente;
  - `matched_names: string[]` su ogni record.
- **Match esatto o per contenimento.** Se `pa="陕西科技大学"` aggancia anche varianti più lunghe (es. un istituto
  affiliato), `matched_names` lo deve dire: il record riporta `match: "exact" | "contains"` per nome. Il server non
  scarta nulla. A decidere è il task.

### D4 — Repo su GitHub

`github.com/iu3qez/epo-ops-mcp`. CI (test unitari e mock OPS) da GitHub Actions; il deploy sull'host self-hosted resta manuale o
via pull dell'immagine, da decidere in pianificazione.

## Requisiti aggiuntivi emersi (non decisioni dell'utente, ma lacune del PRD)

- **R1 — Quota esposta in `ops_status`.** Il criterio di uscita (PRD §12) chiede un consumo sotto i 50 MB, che va
  misurato. `ops_status` riporta anche l'uso della quota OPS: header di quota oraria e settimanale, se OPS li serve
  (vedi §V3), e in ogni caso i byte ricevuti dal processo dall'avvio.
- **R2 — Avvio sempre pulito.** *(Riscritto il 06.12 dopo la scelta di mcp-proxy, vedi piano §1 A8 e §2.)* Il server non
  fa chiamate di rete all'avvio, perché mcp-proxy non isola i figli e un'uscita abbatterebbe gli altri connettori.
  Le credenziali rifiutate (401 `ClientId is Invalid`) diventano un errore strutturato dei tool e `credentials_ok: false`
  in `ops_status`. Le variabili d'ambiente mancanti restano fatali, ma nell'`entrypoint.sh` di mcp-proxy, al deploy.
- **R3 — Bisezione senza sovrapposizioni.** `pd within` è inclusivo agli estremi: le due metà sono
  `[from, mid]` e `[mid+1, to]`, mai `[mid, to]`. Va testato: un giorno contato due volte gonfia `returned` in modo
  invisibile.
- **R4 — Fixture dei 52 documenti dell'edizione 4.** Il criterio di uscita confronta con "un sovrainsieme dei 52
  documenti", che oggi esistono solo nell'artifact. Vanno esportati in `tests/fixtures/edition4.json` prima di
  implementare il test di accettazione.
- **R5 — Il test negativo su CN122942339A dipende dai dati, non dal server.** Se OPS aggiungesse una traduzione EN
  dell'abstract ("synthetic leather"), `txt=leather` lo aggancerebbe senza che il server abbia nulla di sbagliato.
  Il test resta, ma va marcato come *test di contesto sui dati* e un suo fallimento va investigato, non corretto nel
  codice.

## Da verificare prima di pianificare l'implementazione

> **Aggiornamento 06.12:** V4 è chiusa e V1 è chiusa in parte, con i limiti documentati: 240 s per chiamata su
> claude.ai, 60 s al primo byte in Claude Code. Stato completo e decisioni conseguenti in
> `docs/plans/2026-12-06-epo-ops-mcp-plan.md` §1–§2 e §6.
> Il deploy passa da mcp-proxy (OAuth 2.1 già attivo), che sostituisce PRD §10.1.

Si aggiungono ai punti di PRD §13, che restano tutti validi.

- **V1 — Timeout reale di una chiamata tool dal connettore claude.ai** in un task schedulato. Determina il default di
  `OPS_CALL_BUDGET_S`. Se non è documentato, misurarlo con un tool di prova che dorme 30/60/120/300 s.
- **V2 — Lunghezza massima di una query CQL** su OPS e numero massimo di termini in OR. Determina la dimensione dei
  blocchi di D3.
- **V3 — Header di quota OPS** (nomi e semantica) per R1.
- **V4 — Limite di dimensione della risposta di un tool** lato connettore claude.ai. Determina il default di
  `page_size`.
- **V5 — Progress notifications**: se la revisione MCP negoziata (PRD §13.7) le supporta e se il connettore le usa
  per tenere viva una chiamata lunga. Se sì, il budget di D1 può crescere; il cursore resta comunque.

## Fuori scope (confermato)

Tutto PRD §3 e §14. In più: nessun tool `ops_get_biblio` in fase 1 (D2).

## Conseguenze sul task schedulato (PRD §15)

Il prompt del task deve imparare due meccaniche nuove, e vanno scritte come regole, non come suggerimenti:

1. **Ciclo sul cursore:** richiamare finché `next_cursor` non è `null`; riportare i metadati solo dalla pagina con
   `complete: true`.
2. **Abstract su richiesta:** prima passata senza abstract; seconda passata con `include_abstract: true` solo sui
   filoni o sulle finestre che contengono candidati.

## Prossimo passo

Pianificazione dell'implementazione, partendo dalle verifiche V1–V5 e PRD §13. Senza V1 e V4 i default di D1 sono
ipotesi.
