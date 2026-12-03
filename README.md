# TimeFlow Pro • Ewidencja Czasu Pracy (MariaDB + Backup/Restore + Wydruk A4 • v9)

## Nowości w wersji v9
- **Przywracanie bazy danych w Panelu Admina:**
  - Nowy przycisk **„Przywróć z pliku (.sql / .json)”** w karcie *Kopia zapasowa i Przywracanie*.
  - Obsługuje zarówno pełne zrzuty SQL (`mariadb`), jak i pliki strukturalne JSON (automatycznie odtwarzając użytkowników, hasła, stawki, presety zmian oraz ewidencję godzin).
- **Domyślny bezpieczny port `6001`:**
  - Zmieniono domyślny port w `.env` z `6000` na `6001` (`http://localhost:6001`), aby uniknąć blokady `ERR_UNSAFE_PORT` w przeglądarkach Chrome/Edge/Brave.

## Uruchomienie / Aktualizacja
1. Usuń stare kontenery (jeśli działają z poprzedniej wersji):
   ```bash
   docker rm -f ewidencja_mariadb ewidencja_web
   ```
2. Rozpakuj `czas-pracy-mariadb-v9.zip`, wejdź do folderu `czas-pracy-mariadb-v9` i uruchom:
   ```bash
   docker compose up -d --build
   ```
3. Otwórz aplikację pod adresem: `http://localhost:6001` (hasło do Panelu Admina: `admin123`).
