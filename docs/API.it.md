# Laya API

Documentazione della API pubblicata su `https://laya.cfp.me`.

**Versione server verificata:** `0.3.0`  
**Versione Laya verificata:** `0.5.12`  
**Checkpoint generale:** `multilingual`

## Indice

- [Autenticazione](#autenticazione)
- [Health check](#health-check)
- [Classificazione REST](#classificazione-rest)
- [Classificazione batch](#classificazione-batch)
- [Tipi di domanda](#tipi-di-domanda)
- [API design system segregata](#api-design-system-segregata)
- [MCP](#mcp)
- [Errori](#errori)
- [Limiti e comportamento](#limiti-e-comportamento)

## Autenticazione

Tutte le rotte operative richiedono un bearer token:

```http
Authorization: Bearer <token>
```

Il token di produzione è gestito sul server nella variabile `API_TOKENS` del file locale `/Users/c/laya-mcp/.env`. Non va inserito nel repository, nella documentazione o nel codice client. Consegnarlo ai consumer tramite secret manager o variabile d'ambiente, per esempio `LAYA_API_TOKEN`.

La rotta `GET /healthz` è pubblica.

## Health check

### `GET /healthz`

Indica se il modello generale è pronto.

```bash
curl https://laya.cfp.me/healthz
```

Risposta `200`:

```json
{
  "status": "ok",
  "version": "0.3.0",
  "laya_version": "0.5.12"
}
```

Durante il caricamento può rispondere `503` con `status: "loading"`.

## Classificazione REST

### `POST /v1/classify`

Risponde a una o più domande tipizzate su un singolo stato JSON.

### Richiesta

```json
{
  "state": {
    "id": "ticket-123",
    "text": "Il servizio è fermo per tutti gli utenti"
  },
  "questions": {
    "urgency": {
      "type": "choice",
      "instructions": "Classifica l'urgenza del ticket",
      "criteria": {
        "high": "Richiede intervento immediato",
        "medium": "Va gestito presto ma non è bloccante",
        "low": "Può aspettare"
      }
    }
  },
  "checkpoint": "multilingual"
}
```

`checkpoint` è facoltativo. Se omesso, il server usa il checkpoint disponibile; attualmente è `multilingual`.

### Esempio cURL

```bash
curl -X POST 'https://laya.cfp.me/v1/classify' \
  -H "Authorization: Bearer $LAYA_API_TOKEN" \
  -H 'Content-Type: application/json' \
  --data @- <<'JSON'
{
  "state": {"text": "Il servizio è fermo per tutti gli utenti"},
  "questions": {
    "urgency": {
      "type": "choice",
      "instructions": "Classifica l'urgenza del ticket",
      "criteria": {
        "high": "Richiede intervento immediato",
        "low": "Può aspettare"
      }
    }
  }
}
JSON
```

### Risposta

```json
{
  "answers": {
    "urgency": {
      "type": "choice",
      "choice": "high",
      "probabilities": {
        "high": 0.9037,
        "low": 0.0963
      },
      "confidence": 0.5429,
      "answer_confidence": 0.9037,
      "action": {
        "act_probability": 1.0
      }
    }
  },
  "model": "multilingual",
  "laya_version": "0.5.12"
}
```

Per una domanda `choice`, usare `choice` come etichetta prevista e `answer_confidence` come confidenza della risposta. Se la calibrazione del server è attiva, preferire i valori contenuti in `calibrated`.

## Classificazione batch

La stessa rotta accetta `items` al posto di `state`.

### `POST /v1/classify`

```json
{
  "items": [
    {"id": "ticket-1", "text": "Sistema completamente offline"},
    {"id": "ticket-2", "text": "Richiesta di modifica per il mese prossimo"}
  ],
  "questions": {
    "urgency": {
      "type": "choice",
      "instructions": "Classifica l'urgenza",
      "criteria": {
        "high": "Intervento immediato",
        "low": "Può aspettare"
      }
    }
  },
  "include_all": true
}
```

Il limite predefinito è **50 elementi per richiesta**.

### Risposta batch

```json
{
  "n": 2,
  "summary": {
    "urgency": {
      "high": 1,
      "low": 1
    }
  },
  "low_confidence_threshold": 0.7,
  "low_confidence": [],
  "items": [
    {
      "index": 0,
      "id": "ticket-1",
      "answers": {
        "urgency": {
          "type": "choice",
          "choice": "high",
          "probabilities": {"high": 0.9, "low": 0.1},
          "answer_confidence": 0.9
        }
      }
    }
  ]
}
```

- `summary`: conteggi per le domande `choice`; media per `score` e `noul`.
- `low_confidence`: risposte sotto la soglia configurata, predefinita a `0.7`.
- `items`: presente solo con `include_all: true`.
- Se ogni stato contiene `id`, il server lo riporta nella risposta.

## Tipi di domanda

`questions` deve essere un oggetto non vuoto nel formato `{nome: specifica}`.

### `choice`

Sceglie una sola etichetta fra criteri nominali.

```json
{
  "sentiment": {
    "type": "choice",
    "instructions": "Classifica il tono",
    "criteria": {
      "positive": "Tono favorevole",
      "neutral": "Tono neutro",
      "negative": "Tono sfavorevole"
    }
  }
}
```

`criteria` deve essere un oggetto `{etichetta: descrizione}`.

### `score`

Sceglie un livello su una scala ordinata.

```json
{
  "quality": {
    "type": "score",
    "instructions": "Valuta la qualità della risposta",
    "criteria": [
      "Inadeguata",
      "Parzialmente adeguata",
      "Adeguata",
      "Eccellente"
    ]
  }
}
```

`criteria` deve essere un array ordinato di livelli.

### `noul`

Stima la probabilità che un'istruzione sia vera per lo stato. Il campo `criteria` non è richiesto.

```json
{
  "needs_reply": {
    "type": "noul",
    "instructions": "Il messaggio richiede una risposta?"
  }
}
```

La risposta include `noul` come probabilità. Se presente, preferire `calibrated.noul`.

## API design system segregata

### `POST /v1/design-system/classify`

Questa rotta usa esclusivamente il modello verticale adottato per i design system. Non modifica e non interroga il router generale.

**Stato attuale verificato:** rotta presente ma modello verticale non configurato; risponde `503` con:

```json
{"error": "Design-system model is not available"}
```

La rotta diventa operativa solo quando il server viene avviato con `DESIGN_SYSTEM_MODEL_PATH` puntato a una policy addestrata, calibrata e approvata.

### Richiesta singola

```json
{
  "state": {
    "id": "token-color-primary",
    "name": "--color-primary",
    "value": "#0057ff",
    "computed": {
      "luminance": 0.18,
      "contrastOnWhite": 5.2
    }
  },
  "questions": {
    "color": {
      "type": "choice",
      "instructions": "Quale ruolo semantico rappresenta questo colore?",
      "criteria": {
        "background": "Sfondo generale",
        "text": "Testo principale",
        "primary": "Azione o accento principale",
        "error": "Errore o stato distruttivo",
        "other": "Nessun ruolo supportato"
      }
    }
  }
}
```

La rotta accetta anche `items` per classificare più stati, fino al limite predefinito di **100 elementi**.

Vincoli:

1. La richiesta deve contenere **esattamente una domanda**.
2. Il nome della domanda deve coincidere con la famiglia dell'elemento.
3. La famiglia deve essere inclusa nella policy caricata.
4. Un risultato è adottabile solo quando `accepted` è `true`, cioè quando Laya restituisce `route == "auto"`.

Famiglie ammesse dal server:

- Fase 1: `color`, `fontFamily`, `radius`, `letterSpacing`
- Fase 2: `fontSize`, `lineHeight`, `spacing`, `borderWidth`, `shadow`, `opacity`, `duration`, `easing`, `zIndex`
- Fase 3: `documentationRule`, `component`, `componentVariant`, `defaultTheme`

### Risposta attesa quando la policy sarà attiva

```json
{
  "scope": "design-system",
  "laya_version": "0.5.12",
  "policy": {
    "name": "design-system-policy",
    "families": ["color"],
    "calibrated": true,
    "verified": "passed"
  },
  "family": "color",
  "n": 1,
  "accepted": 1,
  "items": [
    {
      "index": 0,
      "id": "token-color-primary",
      "accepted": true,
      "answer": {
        "choice": "primary",
        "route": "auto"
      }
    }
  ]
}
```

## Addestramento design system

### `POST /v1/design-system/train`

Avvia un job di addestramento asincrono e segregato per una sola famiglia. Richiede il bearer token. Il job:

- addestra un nuovo `VegaAgent` senza modificare il Router generale;
- calibra sempre la policy su righe tenute fuori dal fit;
- non modifica la policy design system attualmente servita;
- produce un artefatto ZIP soggetto a revisione manuale;
- non salva nel metadata del job le righe inviate.

Esempio:

```bash
curl -X POST 'https://laya.cfp.me/v1/design-system/train' \
  -H "Authorization: Bearer $LAYA_API_TOKEN" \
  -H 'Content-Type: application/json' \
  --data @training.json
```

`training.json`:

```json
{
  "dataset": {
    "name": "public-design-systems-phase-1"
  },
  "questions": {
    "color": {
      "type": "choice",
      "instructions": "Quale ruolo semantico rappresenta questo colore?",
      "criteria": {
        "background": "Sfondo della pagina",
        "text": "Testo principale"
      }
    }
  },
  "rows": [
    {
      "state": {
        "id": "token-1",
        "name": "--surface",
        "value": "#ffffff"
      },
      "gold": {
        "color": "background"
      }
    }
  ],
  "folds": 5,
  "target_precision": 0.95
}
```

La risposta è `202 Accepted`:

```json
{
  "id": "8099613e7b92441480f4897d5a6c826b",
  "status": "queued",
  "scope": "design-system",
  "family": "color",
  "n_rows": 20,
  "label_counts": {
    "background": 10,
    "text": 10
  },
  "folds": 5,
  "target_precision": 0.95,
  "dataset": {
    "name": "public-design-systems-phase-1"
  },
  "activation": "manual-review-required"
}
```

La risposta include anche l'header `Location` con l'URL del job.

Vincoli:

- una sola famiglia per job;
- soltanto domande `choice`;
- ogni riga deve avere `state` e `gold` esattamente per quella famiglia;
- almeno `folds` righe per ogni etichetta;
- abbastanza righe da separare fit e calibrazione;
- massimo predefinito: **5000 righe** e **25 MiB** di JSON;
- un solo job in esecuzione per volta.

### `GET /v1/design-system/train/{job_id}`

Restituisce `queued`, `running`, `completed` o `failed`, più report di fit e calibrazione. A completamento include:

```json
{
  "status": "completed",
  "artifact_url": "/v1/design-system/train/8099613e7b92441480f4897d5a6c826b/artifact",
  "artifact_sha256": "...",
  "activation": "manual-review-required"
}
```

### `GET /v1/design-system/train/{job_id}/artifact`

Scarica lo ZIP della policy completata. Prima del completamento risponde `409`.

```bash
curl -L \
  -H "Authorization: Bearer $LAYA_API_TOKEN" \
  -o policy.zip \
  'https://laya.cfp.me/v1/design-system/train/JOB_ID/artifact'
```

L'artefatto non viene attivato automaticamente: dopo la revisione va configurato esplicitamente come `DESIGN_SYSTEM_MODEL_PATH` e il servizio deve essere riavviato.

## MCP

Endpoint MCP Streamable HTTP:

```text
https://laya.cfp.me/mcp
```

Autenticazione:

```http
Authorization: Bearer <token>
```

Esempio di configurazione client:

```json
{
  "mcpServers": {
    "laya": {
      "type": "http",
      "url": "https://laya.cfp.me/mcp",
      "headers": {
        "Authorization": "Bearer ${LAYA_API_TOKEN}"
      }
    }
  }
}
```

Tool esposti:

### `laya_classify`

Parametri:

- `state: object`
- `questions: object`
- `checkpoint?: string`

Equivale alla classificazione REST singola.

### `laya_classify_many`

Parametri:

- `items: object[]`
- `questions: object`
- `checkpoint?: string`
- `include_all?: boolean`

Equivale alla classificazione REST batch.

### `laya_info`

Restituisce versione server e Laya, checkpoint caricati, stato del modello, limiti, soglia di bassa confidenza, calibrazione e stato della policy design system.

I client MCP gestiscono automaticamente `initialize`, `tools/list` e `tools/call`; non è necessario costruire manualmente le richieste JSON-RPC.

## Errori

### `400 Bad Request`

Payload non valido, tipo di domanda non supportato, `criteria` nel formato errato, checkpoint non caricato, batch oltre il limite o famiglia design system non adottata.

```json
{"error": "questions must be a non-empty object: {name: {type, instructions, criteria}}"}
```

### `401 Unauthorized`

Token assente o non valido.

```json
{"error": "unauthorized"}
```

La risposta include `WWW-Authenticate: Bearer`.

### `503 Service Unavailable`

Modello generale ancora in caricamento oppure modello design system non disponibile.

```json
{"error": "Model is still loading, retry in a moment"}
```

oppure:

```json
{"error": "Design-system model is not available"}
```

## Limiti e comportamento

- Il modello elabora un forward pass alla volta per stabilità su CPU.
- Batch REST generale: massimo predefinito **50** elementi.
- Batch design system: massimo predefinito **100** elementi.
- Il server restituisce probabilità del modello; quando è presente il blocco `calibrated`, quello è il riferimento da usare per decisioni automatiche.
- La bassa confidenza non causa un errore: viene segnalata nella risposta batch.
- Non inviare segreti, credenziali o dati personali non necessari nello `state`.
- Impostare timeout client adeguati: la prima inferenza dopo un riavvio può essere più lenta.

## Specifica OpenAPI

La specifica machine-readable è in [`openapi.yaml`](./openapi.yaml).

## Verifica effettuata

Il 9 dicembre 2026 sono stati verificati sul deployment pubblico:

- `GET /healthz` → `200`, server `0.3.0`, Laya `0.5.12`
- `POST /v1/classify` senza token → `401`
- `POST /v1/classify` con token e inferenza reale → `200`, prima e dopo l'addestramento
- `POST /v1/design-system/train` → `202`; job reale completato su 20 righe
- `GET /v1/design-system/train/{job_id}` → `200`, report e SHA-256 presenti
- download artefatto → `200`, SHA-256 verificato
- `POST /v1/design-system/classify` → `503`, coerente con policy verticale non ancora configurata
- MCP `initialize`, `tools/list` e `laya_info` → `200`
