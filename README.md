# Shortlist

Find jobs, tailor resumes and track applications through your existing coding assistant.

Your experience and confirmed answers stay in a local knowledge bank. Each resume uses that evidence, and missing details become focused questions. You review the resume and completed form before approving submission.

## Setup

Install [uv](https://docs.astral.sh/uv/getting-started/installation/), then:

```sh
git clone https://github.com/vidhatrashukla/shortlist.git
cd shortlist
uv sync --frozen
uv run --frozen playwright install chromium
```

Ask your coding assistant to read [SKILL.md](SKILL.md). Keep your personal workspace outside this repository. No hosted service or separate model API key is needed.

Try the synthetic example in a new folder:

```sh
uv run --frozen scripts/demo.py ../shortlist-demo
```

The demo uses a fake form and canned review. It does not contact employers.

## Scope

- Searches Ashby and Lever feeds; also accepts pasted job descriptions.
- Saves job snapshots, resume changes, answers and application status.
- Checks resume content and PDF layout. Factual accuracy still needs review.
- Records local timings and failures without putting personal content in telemetry.
- Fills Google Forms through your assistant's browser and prepares application emails for its existing email connector or browser. Each submit or send needs your approval.
- Login and CAPTCHA need you. No email credentials are stored in the skill.

[Usage and limits](references/usage.md) · [Review criteria](references/evidence.md) · [Submission](references/submission.md)

## Tests

```sh
PYTHONPATH=scripts uv run --frozen python -B -m unittest discover -s tests
```

A pinned container setup is included in the [usage guide](references/usage.md#reference-container).

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for setup, tests and pull requests.

## License

[MIT](LICENSE) for the code. Bundled fonts retain their [SIL Open Font License](assets/FONT-LICENSE.txt).
