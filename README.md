# dems

Terrain tile data source for converting FABDEM elevation data into Mapbox GL
`raster-dem` terrain tiles and Cesium quantized-mesh terrain tiles.

## Data source

The default elevation source is FABDEM V1-2 from the University of Bristol:

- Dataset: https://data.bris.ac.uk/data/dataset/s5hqmjcdj8yo2ibzi9b4ew3sn
- License: CC BY-NC-SA 4.0
- Commercial use: contact the FABDEM maintainers

FABDEM data files are not committed to this repository. Downloaded archives are
stored under `data/raw/fabdem/zips/`, with progress recorded in
`data/metadata/fabdem_download_manifest.json`.

## Download FABDEM for China

```bash
python3 scripts/download_fabdem.py --region china
```

The downloader is repeatable. It skips files that are already marked complete in
the manifest and whose local file size matches the upstream size. Partial files
are resumed when the server supports range requests.

## Build Mapbox GL raster-dem tiles

The tile builder converts completed FABDEM zip archives into padded Mapbox
Terrain-RGB PNG tiles that can be used by a Mapbox GL `raster-dem` source. Each
output tile is `514 x 514` pixels: a `512 x 512` logical DEM tile plus a 1 pixel
padding border on every side.

Install GDAL first:

```bash
brew install gdal
```

After the download finishes, run:

```bash
python3 scripts/build_raster_dem_tiles.py --region china --require-all
```

For larger production runs, prefer the faster COG-cache pipeline:

```bash
python3 scripts/build_raster_dem_tiles_fast.py \
  --region china \
  --require-all \
  --max-zoom 12 \
  --processes 4 \
  --cache-block-tiles 16
```

The fast builder first creates reusable Web Mercator Float32 COG cache blocks
under `data/cache/fabdem-3857-cog/`, then cuts Terrain-RGB PNG tiles from those
cache blocks in memory. Re-running the same command resumes both existing COG
cache blocks and existing PNG tiles.

Outputs:

- Extracted GeoTIFFs: `data/processed/fabdem/extracted/`
- Source mosaic VRT: `data/processed/fabdem/fabdem.vrt`
- Fast pipeline COG cache: `data/cache/fabdem-3857-cog/`
- Temporary per-tile Float32 and Terrain-RGB GeoTIFFs:
  `data/processed/fabdem/tile_work/`
- XYZ PNG tiles: `data/tiles/fabdem-raster-dem/{z}/{x}/{y}.png`
- TileJSON: `data/tiles/fabdem-raster-dem/tilejson.json`
- Processing manifest: `data/metadata/fabdem_tiles_manifest.json`

The builder does not materialize one giant Web Mercator DEM. It builds a source
VRT and, for each output tile, warps only that padded tile extent to Float32,
then encodes that tile to Terrain-RGB immediately before writing PNG.

Default tile settings:

- Actual PNG size: `514 x 514`
- Logical DEM tile size: `512 x 512`
- Zoom range: `0-12`
- Scheme: XYZ

For a quick small-area test before processing all of China:

```bash
python3 scripts/build_raster_dem_tiles.py \
  --bbox 115,39,118,42 \
  --max-zoom 9 \
  --tile-url-template "http://localhost:8080/{z}/{x}/{y}.png"
```

Example Mapbox GL source:

```js
map.addSource("terrain", {
  type: "raster-dem",
  tiles: ["http://localhost:8080/{z}/{x}/{y}.png"],
  tileSize: 514,
  maxzoom: 12,
  encoding: "mapbox",
});

map.setTerrain({ source: "terrain", exaggeration: 1.2 });
```

The generated RGB pixels use the Mapbox Terrain-RGB formula:

```text
height_meters = -10000 + ((R * 256 * 256 + G * 256 + B) * 0.1)
```

## Build Cesium quantized-mesh terrain tiles

The Cesium pipeline reuses the same FABDEM GeoTIFF source mosaic, but writes a
separate `quantized-mesh-1.0` output tree for cesium-native:

```text
data/
  processed/
    fabdem/
      fabdem.vrt
  tiles/
    fabdem-raster-dem/
    fabdem-quantized-mesh/
      layer.json
      0/0/0.terrain
      0/1/0.terrain
```

The quantized-mesh output follows Cesium's official default terrain layout:
`projection: EPSG:4326`, `scheme: tms`, and a global-geodetic tile matrix with
two root tiles at level 0. For the Chongqing preview bbox below, z12 terrain
lands under paths such as `12/6519/2721.terrain`.

Install GDAL as above, then install a quantized-mesh generator such as
`ctb-tile` or use `mago-3d-terrainer`. The builder will reuse
`data/processed/fabdem/fabdem.vrt` when it already exists, or rebuild it from
the downloaded FABDEM archives.

```bash
python3 scripts/build_quantized_mesh_tiles.py \
  --region china \
  --require-all \
  --max-zoom 12
```

Outputs:

- Source mosaic VRT: `data/processed/fabdem/fabdem.vrt`
- Quantized Mesh tiles: `data/tiles/fabdem-quantized-mesh/{z}/{x}/{y}.terrain`
- Cesium layer metadata: `data/tiles/fabdem-quantized-mesh/layer.json`
- Processing manifest: `data/metadata/fabdem_quantized_mesh_manifest.json`

If your generator is not named `ctb-tile`, pass a command template:

```bash
python3 scripts/build_quantized_mesh_tiles.py \
  --region china \
  --max-zoom 12 \
  --generator-command "my-terrain-tool --input {vrt} --output {tiles_dir} --min {min_zoom} --max {max_zoom}"
```

Available template fields are `{vrt}`, `{tiles_dir}`, `{layer_json}`,
`{min_zoom}`, `{max_zoom}`, `{west}`, `{south}`, `{east}`, and `{north}`.

For production-style local generation, use `mago-3d-terrainer`. The script
expects the release jar under `tools/` and uses OpenJDK 25 when available:

```bash
python3 scripts/build_quantized_mesh_tiles.py \
  --bbox 106.498,29.608,106.518,29.625 \
  --min-zoom 0 \
  --max-zoom 12 \
  --generator mago \
  --force-layer-json
```

The mago generator uses the same Cesium geodetic tile matrix.

For a quick local compatibility preview without installing an external terrain
generator, use the built-in regular-grid writer on a small bbox and a single
zoom level:

```bash
python3 scripts/build_quantized_mesh_tiles.py \
  --bbox 106.498,29.608,106.518,29.625 \
  --min-zoom 12 \
  --max-zoom 12 \
  --generator internal-grid \
  --grid-size 65 \
  --force-layer-json
```

This mode writes valid `quantized-mesh-1.0` tiles with the same Cesium geodetic
tile matrix, but it is intended for reader/path validation only. Use a
production quantized-mesh generator for the full multi-zoom terrain set and
optimized triangulation.
