# Domáca Cinema

Kodi doplnok (katalóg TMDB + prehrávanie z Webshare.cz) a jeho repozitár pre automatické aktualizácie.

## Inštalácia
1. V Kodi povoľ *Nastavenia → Systém → Doplnky → Neznáme zdroje*.
2. Nainštaluj `repository.domacacinema-1.0.0.zip` cez *Doplnky → Inštalovať zo súboru ZIP*.
3. *Doplnky → Inštalovať z repozitára → Domáca Cinema – repozitár → Video doplnky → Domáca Cinema → Inštalovať*.
4. V nastaveniach doplnku zadaj prihlásenie na Webshare a vlastný TMDB API kľúč.

Nové verzie sa potom inštalujú automaticky.

`python3 build_repo.py` zostaví priečinok `repo/` (addons.xml, md5, ZIPy).
