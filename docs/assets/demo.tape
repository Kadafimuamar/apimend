# The README's hero GIF. Re-render from the repository root after `uv sync`:
#   vhs docs/assets/demo.tape
Output docs/assets/demo.gif

Require uv

Set Shell bash
Set FontSize 16
Set Width 1120
Set Height 450
Set Padding 24
Set TypingSpeed 60ms
Set Theme "Catppuccin Mocha"

Hide
Type `export PATH="$PWD/.venv/bin:$PATH" TMPDIR=/tmp PS1='$ ' && clear`
Enter
Show

Sleep 400ms
Type "apimend demo"
Sleep 600ms
Enter
Wait+Screen@30s /Your code:/
Sleep 5s
