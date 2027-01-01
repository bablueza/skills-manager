# skill-manager

**skill-manager** helps you decide which Claude Code skills to install. It downloads a skill to a holding folder, scans it for risky patterns without running its code, and checks whether it duplicates or overlaps with skills you already have.

When skills overlap, you get a side-by-side table of what each one does, its weak points, its GitHub stars, its install count from skills.sh, and when its repository was last updated. You choose what to install.

For packs with several skills, you can pick which ones to keep on and turn the rest off. Anything skill-manager replaces or removes is backed up first, so you can restore it.

## Install

You need [Claude Code](https://code.claude.com/docs), `git` and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/bablueza/skills-manager.git ~/.claude/skills/skill-manager
```

Then ask Claude Code something like "install the skill owner/repo" or "do I have duplicate skills?", or type `/skill-manager`. If the skill does not show up, start a new session.

To update: `git -C ~/.claude/skills/skill-manager pull`

GitHub limits how many requests you can make without signing in. If star counts come back empty, set `GITHUB_TOKEN` in your environment.

## License

[MIT](LICENSE)

## ภาษาไทย

ช่วยลง skill ของ Claude Code: ตรวจของซ้ำหรือคล้าย ทำตารางเทียบพร้อมดาว GitHub และยอดติดตั้งจาก skills.sh ให้เลือก และปิดบางตัวใน pack ได้

**ใช้งาน:** พิมพ์ใน Claude Code เช่น "ลง skill จาก obra/superpowers", "มี skill ซ้ำกันไหม", "ปิด skill archify-pr" หรือ `/skill-manager`

**ติดตั้ง:** ต้องมี `git` และ [uv](https://docs.astral.sh/uv/) แล้วรัน

```bash
git clone https://github.com/bablueza/skills-manager.git ~/.claude/skills/skill-manager
```

**อัปเดต:** `git -C ~/.claude/skills/skill-manager pull`

**ทดสอบ:** `uv sync && uv run pytest`

ของเดิมที่ถูกแทนที่หรือลบจะย้ายไป `~/.claude/skill-manager/backups/` และกู้คืนได้ด้วยคำสั่ง `restore`
