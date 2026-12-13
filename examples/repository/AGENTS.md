# Working on this project

## Write in plain English

- Write for a reader who is new to the project. Use short sentences and common words.
- Explain each term the first time you use it. Spell out an acronym before you use it:
  write the full words, then the acronym in brackets.
- Use the words in [the glossary](GLOSSARY.md). Add a term there before you rely on it
  in public text, and add its spelling to
  `.vale/styles/config/vocabularies/project/accept.txt`.
- Run `vale --config .vale.ini --no-global .` before you open a pull request and fix
  what it reports.

## Use existing tools before writing custom code

- Before you write new code, check what the platform, framework, or runtime already
  provides, then check for a proven open-source library.
- Don't reimplement capabilities that an existing tool or library already covers unless
  you record why it doesn't fit. Put that reason in the pull request and next to the
  code.
- In a Campo sandbox, check one package at a time: `pip index versions NAME` for Python
  or `npm view NAME version license` for Node. If a package you need is missing and has
  a permissive license, ask your lead for it instead of rewriting it.
- When the same workaround needs a second fix, stop patching it. Open a task to simplify
  it or to let the platform or a library handle it.

## Before you open a pull request

- Answer this in the description: which existing platform feature or open-source library
  did you check before writing new code?
- Run the Vale check above and fix what it reports.
