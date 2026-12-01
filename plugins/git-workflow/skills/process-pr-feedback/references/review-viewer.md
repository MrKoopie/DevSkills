# Review viewer data

Serve [the viewer HTML](../assets/review-viewer.html) and `review.json` in the same
HTTP(S) directory. Use the same HTML for every review and generate only the JSON.
The viewer loads it automatically when opened and keeps point selections local
to the browser. Follow the [skill's access requirements](../SKILL.md) when
sharing a remote preview.

Use UTF-8 JSON with `version` set to `1`. Titles, findings, recommendations,
translations, and video descriptions can be in the user's preferred language.
Keep field names and fixed values such as evidence types as documented. The
viewer interface is in English. Original comment text retains its source
language and formatting.

Here is a complete example.

```json
{
  "version": 1,
  "review": {
    "id": "github:github.com/example/project#42",
    "project": "Example Project",
    "reference": "PR #42",
    "url": "https://github.com/example/project/pull/42"
  },
  "discussions": [
    {
      "id": "discussion_r123",
      "number": 7,
      "title": "Check the cache flag before reading the cache",
      "status": "Valid",
      "observation": "The updated path reads the cache with caching disabled.",
      "evidence": [
        {
          "type": "source",
          "summary": "The target branch checks the flag before reading the cache."
        }
      ],
      "scores": [
        {
          "claim": "Disabled caching still reads the cache",
          "value": 82,
          "rationale": "The change affects disabled-cache requests and the existing flag provides a small, testable fix.",
          "recommendation": "Implement the flag check before the cache read."
        }
      ],
      "proposal": "Check the flag before reading the cache.",
      "url": "https://github.com/example/project/pull/42#discussion_r123",
      "comments": [
        {
          "author": "reviewer",
          "date": "2026-01-15T10:00:00Z",
          "url": "https://github.com/example/project/pull/42#discussion_r123",
          "text": "Please check the flag first.\n\nThe `cache.get()` call runs when caching is disabled.",
          "reactions": [{"emoji": "👍", "count": 2}],
          "translation": {
            "language": "Nederlands",
            "text": "Controleer eerst de vlag.\n\nDe aanroep `cache.get()` gebeurt ook wanneer caching uitstaat."
          }
        },
        {
          "author": "maintainer",
          "date": "2026-01-15T10:05:00Z",
          "url": "https://github.com/example/project/pull/42#discussion_r124",
          "text": "Confirmed.",
          "reactions": []
        }
      ]
    }
  ]
}
```

- Keep the review ID, provider discussion ID and positive discussion number
  stable across refreshes. Use unique IDs and numbers within a review.
- Include at least one evidence entry per discussion. Allowed types are
  `observed`, `fixture`, `external-read-only`, and `source`.
- Add one `scores` entry per scored claim with an integer from 0 to 100. Copy
  the value from the skill's triage result. Give the claim a short label and
  include the evidence-based rationale and recommended action. When there are
  no scored claims, omit `scores` or use an empty array.
- Optional `references` entries use `label`, `url`, and optional `location`.
  Use HTTP(S) source links.
- Include the original thread in `comments`, starting with the opening comment
  and continuing with every reply in chronological order. Copy the provider's
  `body` into `text` verbatim, including newlines, Markdown and empty strings.
  Map the provider's author, `created_at` and `url` to `author`, `date` and
  `url`. Use the separate optional `translation` object with `language` and
  `text`. Older data can still use the legacy `translated` flag.
- Copy each message's `reactions` array with its emoji names or symbols and
  positive counts. Use an empty array when the provider confirms zero reactions
  and `null` when the data is unavailable.
- A `video` has a `description` and a `src` containing the
  complete recording as a `data:video/webm;base64,…` or
  `data:video/mp4;base64,…` URI. Include it for each point that changes or
  references visible GUI behavior. Include the point number, explanation and
  visible result in the recording itself.
