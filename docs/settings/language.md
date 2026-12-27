# Languages

`<settings>/projects.json` · status: **experimental** · schema: [`projects.json`](../../orchestration/schemas/projects.json)

Avalon has two language settings. What you read and what the models write do not have to be the same language.

| Setting | Used for | Set for | Default |
|---|---|---|---|
| `interface_language` | The site, card briefs, notices, reports | The whole install | `en` |
| `work_language` | Prompts, contracts, code comments, commit messages, project documentation | The whole install. A project can have its own | `en` |

Allowed values: `en`, `zh-TW` (Traditional Chinese), `zh-CN` (Simplified Chinese), `ja` (Japanese). The Simplified Chinese and Japanese pages are marked Beta, because no native
speaker has reviewed them yet.

## Change a language

`avalon setup` asks for both. To change them later without the questions:

```sh
avalon setup --yes --interface-language ja --work-language en
```

This also runs the other steps of [setup](../setup.md) again, which change nothing in a working install. Or edit the file by hand:

```json
{
  "interface_language": "ja",
  "work_language": "en",
  "shop": {"repo": "/path/to/avalon-projects/shop", "test": "npm test", "work_language": "ja"}
}
```

On the site, the owner can use the **Language** list in the footer of the home page. The home page is not part of the public repository, so on a new install use the
command or the file. Adding `?lang=ja` to the address of a page shows that page in another language and saves nothing.

## What to know

- **A card's brief must be in the interface language**, otherwise the card is refused when you open it. After you change the interface language, write new briefs in the new one.
- Do not remove `interface_language` from the file. A file without it is treated as `zh-TW`.
- `owner_language` is the old name of `interface_language`. When both are there, the new name wins.
- Names stay in English in every language: Avalon, Grail, Quest, Merlin, Round Table, Questing Beast, and the main navigation.
- Prompts are written in the working language. `zh-CN` and `ja` are only partly translated.
- The switch is not complete. Some messages of the command line and a few prompts are in Traditional Chinese whatever you choose. See [Limits](../limits.md#language).

How the pages get their words: [Interface languages](../i18n.md).
