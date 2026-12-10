# Thumbnail unit ID: minimized browser evidence

`thumbnail_unit_id.redacted.har` is a privacy-reduced excerpt from an actual Synology Photos browser capture, not a synthetic API trace.

The retained Browse.Item.list response has an item `id=101` and `additional.thumbnail.unit_id=202`. The corresponding successful request to Photos’ `/synofoto/api/v2/p/Thumbnail/get` uses `id=202`, `type="unit"`, `size="sm"`, and the same quoted thumbnail cache key. The actual capture contains several requests where item ID and unit ID differ; one is retained.

The host, timestamps, both IDs and cache key are replaced consistently. Headers, cookies, tokens, people, filenames, photo metadata, unrelated requests and all image bodies are removed. Only one minimal metadata row remains. The facade URL is retained honestly: this capture directly proves the ID relationship used by the Photos thumbnail facade, but does not itself capture a `SYNO.Foto.Thumbnail` request through `entry.cgi`, a Browse.Item.get fallback, shared-space behavior, or `xl` size.
