# Review viewer data

Serve [the viewer HTML](../assets/review-viewer.html) and `review.json` in the same
HTTP(S) directory. Use the same HTML for every review and generate only the JSON.
The viewer loads it automatically when opened and keeps point selections local
to the browser. Follow the [skill's access requirements](../SKILL.md) when
sharing a remote preview.

Use UTF-8 JSON with `version` set to `1`. Human-readable content, including
titles, findings, recommendations, and video descriptions, can be in the user's
preferred language. Keep field names and fixed values such as evidence types as
documented. The viewer interface is in English.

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
      "url": "https://github.com/example/project/pull/42#discussion_r123"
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
  Optional `comments` entries use `author`, `text`, and optional `date` and
  `translated`. Preserve comments without a body by using an empty string for
  `text`. Set `translated` to `true` for translated comments. Use HTTP(S) source links.
- An optional `video` has a `description` and a `src` containing the
  complete recording as a `data:video/webm;base64,…` or
  `data:video/mp4;base64,…` URI. Include on-screen explanation in the recording.
