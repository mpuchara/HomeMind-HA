# Decyzje architektoniczne 0.16

- Czysty katalog danych dodatku jest granicą wdrożenia. Źródłem dotychczasowej historii jest API Home Assistant Recorder.
- WebSocket i REST muszą zachować czas zdarzenia i czas odbioru. Czas przyjęcia przez silnik jest odrębnym znacznikiem.
- Trwały intent poprzedza wykonanie Control. Commit wyznacza granicę publikacji konfiguracji, korekt i modeli.
- Dane robocze treningu mają mieścić się w zweryfikowanym RAM. Przed zmianą formatu wejścia konieczne jest porównanie cech, reward i provenance w replay.
