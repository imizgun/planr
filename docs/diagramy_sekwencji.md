# Diagramy sekwencji – Planr

Diagramy odpowiadają aktualnej implementacji. Pokazują trzy główne procesy systemu:

1. Aktualizacja danych planu z systemu źródłowego (`python -m app.cli fetch`).
2. Przeglądanie planu zajęć przez użytkownika (`GET /api/v1/catalog`, `GET /api/v1/schedule`).
3. Logowanie przez Microsoft Entra ID oraz wylogowanie.

---

## 1. Aktualizacja danych planu

Uruchamiana przez Administratora lub harmonogram (`docker compose --profile tools up`). Żądania do systemu źródłowego są wykonywane sekwencyjnie; pełne pobieranie następuje tylko wtedy, gdy zmienił się znacznik „Aktualizacja danych” w stopce którejś ze stron-hubów (chyba że użyto `--force`).

**Rysunek 1. Aktualizacja danych planu**

```mermaid
sequenceDiagram
    autonumber
    actor Admin as Administrator / Harmonogram
    participant CLI as app.cli
    participant RS as RefreshService<br/>(services/refresh.py)
    participant SC as SourceClient<br/>(fetcher)
    participant SRC as System źródłowy<br/>(inf.ug.edu.pl/plan)
    participant ING as IngestService<br/>(services/ingest.py)
    participant RA as Analiza uwag<br/>(parsing/remarks)
    participant EL as ElectiveLinker<br/>(services/electives.py)
    participant DB as PostgreSQL

    Admin->>CLI: fetch [--force]
    CLI->>RS: refresh(session, source, force)

    Note over RS,SRC: Wykrywanie zmian
    loop dla każdego huba (?dialog=grupa, /fiz/)
        RS->>SC: get_text(hub_url)
        SC->>SRC: GET hub
        SRC-->>SC: HTML
        SC-->>RS: HTML + znacznik ze stopki
    end
    RS->>DB: SELECT source_stamps
    DB-->>RS: zapisane znaczniki

    alt brak zmian i brak --force
        RS-->>CLI: RefreshReport(status="unchanged")
        CLI-->>Admin: "unchanged"
    else znaczniki się zmieniły lub --force
        Note over RS,SRC: Krok 2 – przeszukanie kierunków i fakultetów
        loop dla każdego kierunku z huba
            RS->>SC: get_text(?grupa=<id>)
            SC->>SRC: GET ?grupa=<id>
            SRC-->>SC: HTML (nazwa kierunku, FAID-y)
            loop dla każdego FAID
                RS->>SC: get_text(?zajecia=<faid>&format=csv)
                SC->>SRC: GET CSV fakultetu
                SRC-->>SC: CSV
            end
        end
        Note right of RS: dowolny błąd przerywa całą aktualizację

        Note over RS,SRC: Krok 1 – główny plan
        RS->>SC: fetch_plans()
        loop dla każdej strony źródłowej
            SC->>SRC: GET ?student=.*&...&format=csv
            SRC-->>SC: CSV planu
        end
        SC-->>RS: lista zrzutów CSV

        RS->>ING: ingest(zrzuty, program_ids)
        ING->>ING: walidacja i scalenie CSV (merge_sources)
        ING->>DB: SELECT bieżący snapshot
        alt ta sama wersja treści i brak --force
            ING->>DB: UPDATE snapshot.fetched_at
        else nowa wersja
            ING->>DB: INSERT snapshot (is_current = true)
            loop dla każdego wiersza
                ING->>RA: analyze_remark(uwaga)
                RA->>RA: regex → (LLM) → fallback
                RA-->>ING: RemarkResult (zmiany, needs_review)
                ING->>DB: UPSERT slot, prowadzący, uwaga, cele
            end
            ING->>DB: dezaktywacja nieobecnych slotów
        end
        ING-->>RS: IngestReport

        RS->>EL: link_electives(crawl)
        EL->>DB: zapis przypisań fakultetów do kierunków
        EL-->>RS: LinkReport

        RS->>DB: zapis znaczników źródła (COMMIT)
        RS-->>CLI: RefreshReport(status="refreshed")
        CLI-->>Admin: statystyki aktualizacji
    end
```

---

## 2. Przeglądanie planu zajęć

Plan jest w całości opisany parametrami adresu URL (link można udostępnić). Ostatni wybór jest dodatkowo zapamiętywany w `localStorage`. Żądania użytkowników nigdy nie trafiają do systemu źródłowego – odpowiedzi budowane są wyłącznie z bazy danych.

**Rysunek 2. Przeglądanie planu zajęć**

```mermaid
sequenceDiagram
    autonumber
    actor U as Użytkownik (Gość / Student)
    participant PP as PlanPage<br/>(Angular)
    participant PS as PlanSettings
    participant LS as localStorage
    participant API as ScheduleApi<br/>(httpResource)
    participant NG as Nginx
    participant BE as FastAPI<br/>(api/v1/routes.py)
    participant SV as build_catalog /<br/>build_schedule
    participant DB as PostgreSQL

    U->>PP: otwiera /?program=…&group=…&from=…&to=…
    PP->>PS: inicjalizacja
    PS->>LS: odczyt planr.settings
    LS-->>PS: ostatni wybór, tryb widoku
    opt URL bez planu lub bez tygodnia
        PS->>PS: uzupełnia URL (replaceUrl)
    end

    PP->>API: catalog()
    API->>NG: GET /api/v1/catalog
    NG->>BE: proxy_pass
    BE->>SV: build_catalog(session)
    SV->>DB: kierunki, grupy, fakultety
    DB-->>SV: dane bieżącego snapshotu
    alt brak danych
        BE-->>NG: 503
    else
        SV-->>BE: CatalogResponse
        BE-->>NG: 200 JSON
    end
    NG-->>API: odpaowiedź
    API-->>PP: catalog.value()
    PP-->>U: formularz kierunku, grup i fakultetów

    PP->>API: schedule(query)
    API->>NG: GET /api/v1/schedule?program&group*&elective*&from&to
    NG->>BE: proxy_pass
    BE->>SV: build_schedule(...)
    SV->>DB: sloty kierunku/grup + wybranych fakultetów
    DB-->>SV: sloty z uwagami i prowadzącymi
    SV->>SV: wyliczenie wartości obowiązujących (effective)
    alt nieznany kierunek
        BE-->>NG: 404
    else błędne zapytanie (from > to, zła grupa)
        BE-->>NG: 422
    else
        SV-->>BE: ScheduleResponse
        BE-->>NG: 200 JSON
    end
    NG-->>API: odpowiedź
    API-->>PP: schedule.value()
    PP-->>U: widok tygodnia (StudyWeek)

    U->>PP: zmiana grup / fakultetów / tygodnia
    PP->>PS: setGroups / setElectives / stepWeek
    PS->>PS: router.navigate (parametry URL)
    PS->>LS: zapis wyboru
    Note over PS,API: zmiana sygnału zapytania → httpResource<br/>automatycznie ponawia GET /api/v1/schedule
```

---

## 3. Logowanie przez Microsoft Entra ID i wylogowanie

Logowanie jest wyłączone (`503`), dopóki nie zostanie skonfigurowane Entra ID. Stan transakcji logowania przechowywany jest w podpisanym ciasteczku `planr_login`; sesja to losowy token w ciasteczku HttpOnly, którego skrót SHA‑256 zapisany jest w bazie.

**Rysunek 3. Logowanie i wylogowanie**

```mermaid
sequenceDiagram
    autonumber
    actor U as Użytkownik
    participant B as Przeglądarka (SPA)
    participant BE as FastAPI<br/>(api/v1/auth.py)
    participant AS as AuthService<br/>(auth/service.py)
    participant OIDC as EntraOIDCClient
    participant IDP as Microsoft Entra ID
    participant DB as PostgreSQL

    U->>B: „Zaloguj się”
    B->>BE: GET /api/v1/auth/login?return_to=/…
    BE->>BE: safe_return_path, nowa para PKCE, state, nonce
    BE->>OIDC: authorization_url(state, nonce, challenge)
    OIDC->>IDP: GET metadane OIDC (cache)
    IDP-->>OIDC: endpointy
    OIDC-->>BE: URL autoryzacji
    BE-->>B: 302 → Entra + Set-Cookie planr_login (podpisane, 10 min)

    B->>IDP: strona logowania Microsoft
    U->>IDP: dane logowania
    IDP-->>B: 302 → /api/v1/auth/callback?code&state

    B->>BE: GET /api/v1/auth/callback?code&state (+ planr_login)
    BE->>AS: decode_login_tx(cookie)
    alt brak / wygasłe / podrobione ciasteczko, błąd lub state ≠ tx.state
        BE-->>B: 302 → return_to?auth_error=failed|cancelled
    else poprawna transakcja
        BE->>OIDC: redeem_code(code, verifier, nonce)
        OIDC->>IDP: POST token endpoint
        IDP-->>OIDC: id_token
        OIDC->>IDP: GET JWKS (klucz podpisu)
        OIDC->>OIDC: weryfikacja podpisu, aud, iss, nonce, tid
        OIDC-->>BE: Identity(tenant, subject, email, name)
        alt domena e‑mail spoza uczelni
            BE-->>B: 302 → return_to?auth_error=domain
        else
            BE->>AS: upsert_user(identity)
            AS->>DB: SELECT / INSERT users
            DB-->>AS: user, created
            alt konto zablokowane
                BE-->>B: 302 → return_to?auth_error=blocked
            else
                BE->>AS: create_session(user)
                AS->>DB: DELETE wygasłe sesje, INSERT user_sessions(hash tokenu)
                BE->>DB: COMMIT
                BE-->>B: 302 → return_to[?auth=first_login]<br/>Set-Cookie sesji (HttpOnly), usunięcie planr_login
            end
        end
    end

    B->>BE: GET /api/v1/me (ciasteczko sesji)
    BE->>AS: get_session_user(token)
    AS->>DB: SELECT user_sessions WHERE hash i nie wygasła
    alt brak sesji
        BE-->>B: 401
    else konto zablokowane
        BE-->>B: 403
    else
        BE-->>B: 200 MeResponse (rola, reputacja…)
    end

    U->>B: „Wyloguj się”
    B->>BE: POST /api/v1/auth/logout
    BE->>AS: delete_session(token)
    AS->>DB: DELETE user_sessions
    BE-->>B: 204 + usunięcie ciasteczka sesji
```
