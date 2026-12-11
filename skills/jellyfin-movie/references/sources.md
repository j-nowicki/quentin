# Search sources and release checks

## Search order

1. **The Pirate Bay via APIBay.** Use the public index from the browser. The search response identifies candidate releases. Inspect the detail page and file list for each serious candidate. Compare exact titles and years because a title query can return remakes, sequels and unrelated material. [APIBay](https://apibay.org/) · [The Pirate Bay](https://thepiratebay.org/)
2. **1337x.** If the primary index is insufficient, use the public release page to check the file listing, edition, group and technical description. A challenge page or unavailable domain counts as an unavailable source. Do not send private credentials or follow an unsolicited mirror. [1337x](https://1337x.to/)

With the APIBay layout, `q.php?q=<URL-encoded title>&cat=207` searches the 1080p movie category. `t.php?id=<result ID>` retrieves release details and `f.php?id=<result ID>` requests the file list. These are source-site paths and may change. Seed and size fields may arrive as strings. Convert sizes to GiB using 1,073,741,824 bytes per GiB before comparing limits. Use the actual info hash supplied by the index. If the release has no usable torrent reference under the available submission contract, continue the search.

Earlier research also evaluated TorrentGalaxy, YTS and unofficial 1337x mirrors. They were recorded as unavailable, unreliable or unrelated at the time. This profile does not use them as automatic fallbacks.

## Evidence worth keeping

| Question | Strong evidence |
| --- | --- |
| Is this the right film? | Exact title, release year and cut corroborated by film and release credits |
| Is the source genuinely 1080p class? | Release-specific NFO or MediaInfo, progressive dimensions, scan type and credible master description |
| Will the first track play the original language? | Film's original language plus the actual release's ordered audio tracks and track titles |
| Is the selected file plausible? | One feature-length main file, reasonable size, no executable or archive payload, source listing consistent with the release |
| Are the subtitles usable? | Authorship or official provenance, matching release/cut and timing evidence for each requested language |
| Is the poster right? | Matching theatrical art identified by title, year and cast in a distributor catalog or [IMP Awards](https://www.impawards.com/) |

Keep the source of each observation. A technical claim copied across sites may still originate from the same unverified uploader. If evidence conflicts, use a different release or report exactly what remains unresolved.
