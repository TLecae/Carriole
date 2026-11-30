# ADR 0061 — Nuages de points : laspy et lazrs, une ligne par fichier

- **Statut** : accepté
- **Date** : 2026-11-30
- **Complète** : ADR 0026 (rasters), 0050 (budget de cœurs)

## Contexte
Les données LiDAR (dalles LAS/LAZ de 1 km², 10 à 40 millions de points chacune, déjà classées) servent à produire des
MNT, MNS et MNH, et à mesurer des hauteurs (bâtiments, végétation). Carriole doit les lire dans un flux, sur Windows et
Linux, avec l'installeur et l'image Docker actuels : des roues pip seulement, aucune bibliothèque système.

## Décisions
- **laspy + lazrs, pas PDAL.** Sur PyPI, PDAL n'est qu'un paquet source qui exige la bibliothèque C++ PDAL installée
  sur le système : l'installeur (`uv export` puis `uv pip install`) et l'image (`uv sync`) ne peuvent pas l'embarquer
  sans conda. laspy (BSD-2, Python et numpy) lit LAS 1.0 à 1.4 et COPC ; lazrs (MIT, Rust) décompresse le LAZ et
  publie des roues Windows et Linux. Mesure (20 M de points en 4 dalles LAZ, 12 cœurs) : 1,2 s avec le décodeur
  parallèle, 7,3 s avec le décodeur simple, 9,6 s avec quatre décodeurs simples en parallèle (ils gardent le GIL).
- **Un port nuage de points est une table Arrow dont chaque ligne est un fichier**, comme un port raster : colonne
  `pointcloud` (struct : `uri`, `format`, `version`, `point_format`, `point_count`, `crs`, `bounds`, `dimensions`),
  `geometry` (emprise 2D) et les attributs. Aucun nouveau type de port : filtres, jointures et inspecteur marchent tels
  quels ; la carte montre les emprises. Un modificateur de nuages refuse une entrée sans colonne `pointcloud`.
- **Les points ne passent jamais par Arrow.** `PointCloudReader` ne lit que les en-têtes ; les calculs lisent les
  points dans le fichier par paquets (`chunk_iterator`), en ne décompressant que les champs utiles (LAZ 1.4 :
  x, y, retours, classe et ses indicateurs, plus z ou l'intensité au besoin).
- **Système de coordonnées** : la partie plane d'un système composé (Lambert-93 + NGF-IGN69 → EPSG:2154) ; un réglage
  le remplace s'il manque ou s'il est faux.
- **Cœurs** : le décodeur parallèle de lazrs tourne sur un pool de threads propre au processus, créé à la première
  lecture. Il reçoit le budget de cœurs du moteur (`RAYON_NUM_THREADS` = `duck.machine_threads()`, sauf variable déjà
  posée) ; les fichiers sont lus l'un après l'autre.
- **Filtres communs** : le bruit (classes 7 et 18) et les points retenus (*withheld*) sont écartés, sauf classes
  demandées explicitement ; retours au choix (tous, premiers, derniers, uniques). Les classes se testent par
  comparaisons directes (`np.isin` est dix fois plus lent sur 25 M de points).
- **`PointCloudToRaster`** produit un port raster (ADR 0026) : un GeoTIFF par fichier, puis un VRT qui les assemble.
  - **Grille globale** : le pixel d'un point est (floor(x / pas), floor(y / pas)), quelle que soit la dalle ; les
    grilles des dalles voisines coïncident. Calcul en entiers 32 bits, exact, quand le pas et le décalage du fichier
    sont des multiples de son échelle (cas courant), en flottants sinon.
  - **Réductions vectorisées** sur les valeurs brutes entières (exactes) : `ufunc.at` pour max et min, `bincount` pour
    mean, count et density ; median et majority trient une clé int64 (pixel << 32 | valeur), 25 fois plus vite que
    `np.lexsort`, ce qui demande de garder les points d'une dalle en mémoire.
  - **Pixels partagés** : quand la limite entre deux dalles ne tombe pas sur un multiple du pas, ou quand des fichiers se
    recouvrent (bandes de vol), les pixels communs (rectangles trouvés par un `STRtree` sur les grilles) reçoivent des
    points des deux fichiers. Ces points sont mis de côté pendant la lecture, puis ces pixels sont recalculés sur
    l'ensemble et réécrits dans chaque dalle : le résultat est celui d'un fichier unique. Coût nul quand les dalles se
    touchent sur une limite de pixel.
  - **Comblement** (`fill_distance`) : `rasterio.fill.fillnodata` sur la fenêtre de chaque dalle élargie de la distance
    de recherche, lue dans la mosaïque de toutes les dalles : pas de couture. Les dalles intermédiaires sont écrites en
    LZW (quatre fois plus rapide que DEFLATE) puis supprimées.
  - **Mémoire** : pixels de la dalle, points d'un paquet, clés de median / majority et points partagés sont comptés
    avant lecture contre le budget du run ; au-delà, un message dit quoi faire. La taille des paquets découle du budget.
  - Mesure (4 dalles synthétiques de 1 km² et 25 M de points, pixel de 0,5 m, 7 cœurs, budget 8 Go) : MNS 13,5 s,
    MNT comblé sur 30 m 18,3 s, médiane 18,6 s, pic 1,6 à 2,2 Go. La décompression en prend la moitié.

## Conséquences
- Pas de classification du sol : les nuages doivent être déjà classés (cas des données diffusées).
- Pas de reprojection des points : un calcul garde le système des fichiers.
- Fichiers locaux et partages seulement ; la lecture d'un COPC distant par plages viendra plus tard.
- Le pool de lazrs est fixé à la première lecture du processus : un budget de cœurs modifié ensuite vaut pour lui au
  prochain démarrage du moteur.
