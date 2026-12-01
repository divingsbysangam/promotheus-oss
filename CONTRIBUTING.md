# Contributing

Use Python 3.12 and [uv](https://docs.astral.sh/uv/getting-started/installation/).

```sh
uv sync --locked --python 3.12
uv run --locked --python 3.12 python -m unittest discover -s tests -v
```

For changes to Slack delivery, OAuth, or connected tools, use test doubles or a
workspace you control. Include a brief description of the behavior and how you
verified it in your pull request. Keep client secrets, tokens, personal data,
database files, and `.env` outside Git. Use [`.env.example`](.env.example) to
document new configuration with empty values or safe defaults.
