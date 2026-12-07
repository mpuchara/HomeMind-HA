# Testy regresji

Windows, Python 3.11, 61 zaliczonych przypadków w plikach:
- `tests/test_release_134_state_event_pipeline.py`
- `tests/test_release_117_ha_websocket_id_order.py`
- `tests/test_release_227_ingress_corruption.py`

Regresja rozdziela czas ramki od czasu wykonania i sprawdza jego zachowanie w stanie encji, provenance oraz kolejce archiwum. Testy obejmują też duplikaty, zdarzenia spóźnione i kwarantannę danych po błędzie SQLite.

Dodatkowe przypadki pokrywają kompozycję F23, świeżość stanów, odczyt archiwum podczas commitu i rollbacku, buforowanie podczas kontencji oraz batching REST:
- `tests/test_runtime_composition_f23.py`
- `tests/test_release_225_state_freshness.py`
- `tests/test_release_196_deferred_contention.py`
- `tests/test_poll_batch_01525.py`

Konwersja epoch zaczyna od jawnej strefy UTC, aby lokalny czas historii działał również dla wczesnych znaczników w Windows.

Transport aktywny: `tests/test_state_event_transport.py` sprawdza odbiór przy zablokowanym konsumencie, limit rekordów i bajtów, uzgodnienie starszej odpowiedzi REST z nowszą ramką oraz blokadę wysyłki do HA przy awarii sesji. Zestaw regresji transportu, kompozycji, historii i świeżości: 105 testów i 4 podtesty. Osobny zestaw transportu, Executor i Candidate: 62 testy. Wyniki zestawów częściowo się pokrywają.

Po przeniesieniu podstawowego statusu do indeksu RAM wspólny zestaw transportu, startupu, świeżości, historii, kompozycji, Executor i Candidate zaliczył 169 testów i 4 podtesty. Po zmianie obsługi przejściowej awarii sesji transportu zestaw transportu i własności połączeń SQLite zaliczył 16 testów.
