# Testy regresji

Windows, Python 3.11, 20 zaliczonych przypadków w plikach:
- `tests/test_release_134_state_event_pipeline.py`
- `tests/test_release_117_ha_websocket_id_order.py`
- `tests/test_release_227_ingress_corruption.py`

Regresja rozdziela czas ramki od czasu wykonania i sprawdza jego zachowanie w stanie encji, provenance oraz kolejce archiwum. Testy obejmują też duplikaty, zdarzenia spóźnione i kwarantannę danych po błędzie SQLite.
