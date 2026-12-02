# PanelWatch — GitHub Pages edition

Magyar nyelvű, statikus képregény-megjelenés követő prototípus. A GitHub Actions naponta begyűjti a következő két hónap katalógusjelöltjeit, a GitHub Pages pedig kiszolgálja a felületet.

## Fontos adatvédelmi határ

- A Pages weboldal és a `data/releases.json` **publikus**.
- A saját gyűjteményed, beszerzési áraiddal és jegyzeteiddel a böngésződ `localStorage` tárhelyére kerül. Ez nem szinkronizál eszközök között, és böngészőadat-törléskor elveszhet.
- A saját gyűjteményt/árakat soha ne commitold a publikus repositoryba.
- Exportáld rendszeresen a felületen található JSON export funkcióval, és tartsd biztonságos, privát helyen.

## Telepítés GitHub Free-fiókkal

1. Hozz létre egy **public** repositoryt `panelwatch` néven.
2. Töltsd fel ennek a csomagnak a teljes tartalmát a repository gyökerébe (ne a ZIP-et töltsd fel, hanem a kicsomagolt fájlokat).
3. GitHubon: **Settings → Pages → Build and deployment → Source: Deploy from a branch**.
4. Válaszd a `main` branch-et és a `/(root)` mappát, majd Save.
5. Várd meg a Pages buildet; a címed jellemzően `https://FELHASZNALONEV.github.io/panelwatch/` lesz.
6. A napi adatgyűjtés automatikusan indul. Kézzel: **Actions → Update PanelWatch release candidates → Run workflow**.

## Mit gyűjt az automatizmus?

A `scripts/collect.py` a FindMeComics solicitations oldalairól keresi a `NEW #1` jelölteket a futás napjától számított két hónapos időablakban. A találatokat `candidate` / `review` státusszal rögzíti. A jelölés **nem bizonyítja**, hogy valódi új ongoing vagy minisorozat-indításról van szó. A one-shot, special, facsimile, manga és gyűjteményes kiadások kizárása részben cím-alapú; emberi ellenőrzés szükséges.

A gyűjtő jelenlegi verziója nem tölti ki megbízhatóan a kreatív stábot, borítókat, első megjelenéseket vagy lezárt másodpiaci eladásokat. Az 5/10 pontszámok semleges alapértékek, nem piaci ajánlások. A scraper forrásoldalának HTML-változása vagy hozzáférési korlátozása megakaszthatja a gyűjtést; az Actions futási naplóját ellenőrizd.

## Fájlok

- `index.html` — webes felület
- `data/releases.json` — publikus jelölt-adatbázis
- `scripts/collect.py` — jelöltgyűjtő
- `.github/workflows/update.yml` — napi és kézi GitHub Actions futtatás

## Licenc és forrás

A projekt prototípus. A katalógusadatok és borítóképek jogállását, attribúcióját és az adott forrás feltételeit publikálás előtt ellenőrizd. A kiadói védjegyek és borítók a jogtulajdonosoké.
