# Zi² v2 — Imagerie AFM multicanal HF2LI (synchronisation TTL)

Évolution multithread de [Zi²](https://github.com/UnlikelyBuddy1/ZI2) (Adrianos Sidiras Galante & David Albertini, INL 2020) : images AFM construites à partir des canaux de la HF2LI (Zurich Instruments), synchronisées sur les TTL start-of-line / start-of-frame du microscope (Nanoscope V). Sans Tkinter ni matplotlib, à mémoire bornée.

## Câblage TTL (façade HF2LI, coax 50 Ω)
- Start of Line (SOL) → DIO bit **0**
- Start of Frame (SOF) → DIO bit **1**

## Lancer

```
python zi2_imager.py          # acquisition réelle, interface sur http://127.0.0.1:8050
python zi2_imager.py --sim    # mode simulation (sans HF2LI, pour tester)
python zi2_imager.py --diag   # diagnostic (nœuds du module DAQ, DIO, démods)
```

Puis ouvrir http://127.0.0.1:8050 dans un navigateur.

## Dépendances
```
pip install numpy zhinst gwyfile   # gwyfile optionnel (export .gwy Gwyddion)
```

## Définitions
- **1 ligne AFM = 1 trace + 1 retrace** ; la fréquence de balayage (Hz) est le nombre de cycles trace+retrace par seconde. La grille interne compte 2 rangées par ligne (trace et retrace stockés séparément).

## Architecture (ce qui change de Zi² v1)
- Le **module Data Acquisition de la HF2LI** remplit la grille dans l'instrument : chaque front montant du SOL (DIO bit 0) = une ligne. Python ne lit que les lignes finies (`read(True)` avec vidage, `historylength 1`) → mémoire bornée à une grille `taille × 2 × taille` par canal, jamais d'accumulation.
- **Fils séparés** : acquisition (module), serveur web, sauvegarde disque asynchrone ; compteur de génération pour garantir l'arrêt des fils.
- Interface web locale (navigateur) : canvas par canal, image qui se construit ligne par ligne, trace/retrace/both, colormaps, canaux au choix (r, theta, x, y, frequency, auxin).
- Sauvegarde automatique à la fin de chaque image : `.npz` (numpy) + `.json` (métadonnées) + `.gwy` (Gwyddion, si `gwyfile` installé) dans `saved_data/`.

## Crédits

Zi² est né en 2020 au laboratoire [INL](https://inl.cnrs.fr) (CNRS, Villeneuve-d'Ascq) : **Adrianos Sidiras Galante** en a écrit la version originale, avec David Albertini, pour l'imagerie AFM multicanal sur HF2LI. Toute la filiation de Zi² v2 — l'idée de rasteriser dans l'instrument, la synchronisation TTL SOL/SOF, le suivi des demodulateurs — vient directement de son travail. Zi² v2 n'existerait pas sans lui : ce logiciel est construit sur ses épaules, et s'appelle Zi² en son honneur.

- Zi² v1 : [github.com/UnlikelyBuddy1/ZI2](https://github.com/UnlikelyBuddy1/ZI2) (Adrianos Sidiras Galante & David Albertini, INL 2020)
- Zi² v2 : refonte multithread, interface web temps réel et mémoire bornée, par David Albertini.

## Licence

Copyright © 2020 Adrianos Sidiras Galante & David Albertini (CNRS, INL)

Ce logiciel est un logiciel libre ; vous pouvez le redistribuer et/ou le modifier selon les termes de la **GNU General Public License version 3** (texte intégral dans le fichier [LICENSE](LICENSE)), publiée par la Free Software Foundation.

En tant que logiciel issu du CNRS, il est alternativement mis à disposition sous **CeCILL v2.1** ([www.cecill.info](https://cecill.info/licences/Licence_CeCILL_V2.1-fr.html)), licence libre française compatible GPL-3.0 : vous pouvez choisir celle des deux licences qui convient à votre usage.

En résumé : toute redistribution, et tout travail dérivé, doit rester open source sous GPL-3.0 ou CeCILL.

## Fichiers
- `zi2_imager.py` — backend + serveur web (port 8050, local uniquement)
- `index.html` — interface
- `zi2_config.json` — réglages persistants (créé au premier lancement)
- `saved_data/` — images sauvegardées

## Crédits
- Zi² (2020) : Adrianos Sidiras Galante, avec David Albertini (INL CNRS UMR 5270)
- Zi² v2 (2026) : David Albertini, développé avec l'aide de Vibe (Mistral AI)
