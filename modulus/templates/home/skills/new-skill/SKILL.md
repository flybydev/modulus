---
name: new-skill
description: Write a new skill (a SKILL.md folder of instructions agents load when a task needs them). Use when asked to create, write or add a skill.
---

A skill is a folder whose name is the skill's name, holding a SKILL.md:

```markdown
---
name: <the folder's name: lowercase letters, digits and hyphens>
description: <what it does, and when to use it, in one or two sentences>
---

<the instructions>
```

Where it goes:

- In the repository you're working on, `.modulus/skills/<name>/` (or `.claude/skills/<name>/`): for skills about this repository, shared with everyone who works on it.
- In the Modulus home project, `~/.modulus/skills/<name>/`: for skills that apply everywhere.

Ask which one if it isn't clear from the request.

Writing it well:

1. The description is all an agent sees when deciding whether to load the skill. Say what the skill does and the requests it's for, with the words people use ("release", "publish", "cut a version").
2. The instructions are steps to follow, in order, specific to the task: commands to run, files to change, checks to make, and what to report. Leave out what any capable engineer already knows.
3. Keep SKILL.md short. Put long reference material (a style guide, an API's details) in other files in the folder, and say in the instructions when to read them.
4. Put scripts the steps run in the folder too, and refer to them as `{skill_dir}/script.py`: that is replaced with the folder's path when the skill is loaded.

Then check the frontmatter by running `modulus verify` in the home project (`modulus --project ~/.modulus verify`), and say where the skill is and how to use it.
