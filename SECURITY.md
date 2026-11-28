# Security

Keep keys and private data out of issues and pull requests. Use GitHub private
vulnerability reporting if this project offers it. If it doesn't, contact the maintainer
through their GitHub profile to agree on a private channel. Keep the report private
until that channel exists.

Workers must never receive owner keys, signing keys, collector keys or rights to make a
repository public. Tests use fake secrets. A passing scan can't prove that a service is
safe. Check who can read its files and call its endpoints too.
