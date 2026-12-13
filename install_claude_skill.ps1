param(
    [switch]$UpdateClaudeMd
)

$ErrorActionPreference = "Stop"

$RepoDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$DelegatePy = Join-Path $RepoDir "delegate.py"
$TemplateSkill = Join-Path $RepoDir "skills\delegate\SKILL.md"
$EnvFile = Join-Path $RepoDir ".env"

if (-not (Test-Path $TemplateSkill)) {
    throw "Missing template skill at $TemplateSkill"
}

# Read AI_PLANS_ROOT from .env if present, else %USERPROFILE%\Documents\ai-plans
$PlansRoot = $env:AI_PLANS_ROOT
if ([string]::IsNullOrWhiteSpace($PlansRoot) -and (Test-Path $EnvFile)) {
    foreach ($line in Get-Content $EnvFile) {
        $trimmed = $line.Trim()
        if ($trimmed -match '^AI_PLANS_ROOT\s*=\s*(.+)$') {
            $val = $Matches[1].Trim().Trim('"').Trim("'")
            if (-not [string]::IsNullOrWhiteSpace($val)) {
                $PlansRoot = $val
            }
            break
        }
    }
}
if ([string]::IsNullOrWhiteSpace($PlansRoot)) {
    $PlansRoot = Join-Path ([Environment]::GetFolderPath("MyDocuments")) "ai-plans"
}

# Ensure central plans folder and README exist
New-Item -ItemType Directory -Path $PlansRoot -Force | Out-Null
$PlansReadme = Join-Path $PlansRoot "README.md"
if (-not (Test-Path $PlansReadme)) {
    @"
# Central Plans & Handoffs

Shared workspace for cross-agent plans and handoffs so Claude Code, Codex, and Antigravity share context cleanly.

## Structure
- `<project>/HANDOFF.md`: concise rolling state (`<= 40` lines)
- `<project>/plans/`: open plans
- `<project>/done/`: completed plans
"@ | Set-Content -Path $PlansReadme -Encoding UTF8
}

# Render and install ~/.claude/skills/delegate/SKILL.md
$ClaudeDir = Join-Path $env:USERPROFILE ".claude"
$TargetSkillDir = Join-Path $ClaudeDir "skills\delegate"
$TargetSkill = Join-Path $TargetSkillDir "SKILL.md"
New-Item -ItemType Directory -Path $TargetSkillDir -Force | Out-Null

$content = Get-Content -Path $TemplateSkill -Raw -Encoding UTF8
$content = $content.Replace("{{DELEGATE_PY}}", $DelegatePy).Replace("{{PLANS_ROOT}}", $PlansRoot)
Set-Content -Path $TargetSkill -Value $content -Encoding UTF8 -NoNewline
Write-Host "Installed Claude Code skill: $TargetSkill"

# Idempotently add Delegation & Shared Plans section to ~/.claude/CLAUDE.md
$ClaudeMd = Join-Path $ClaudeDir "CLAUDE.md"
$SectionBlock = @"
## Delegation & Shared Plans
- Check live quota and offload multi-file or heavy tasks to Codex / Gemini via the `delegate` skill (``$DelegatePy``) whenever Claude quota is low or asked to offload.
- Store cross-agent handoffs and central plans under ``$PlansRoot\<project>\`` (``HANDOFF.md``, ``plans/``, ``done/``) so Claude Code, Codex, and Antigravity share context with minimal overhead.
"@

if (-not (Test-Path $ClaudeMd)) {
    Set-Content -Path $ClaudeMd -Value $SectionBlock -Encoding UTF8
    Write-Host "Created $ClaudeMd with Delegation & Shared Plans section."
} else {
    $existingMd = Get-Content -Path $ClaudeMd -Raw -Encoding UTF8
    if ($existingMd -notmatch '(?m)^## Delegation & Shared Plans\s*$') {
        $sep = if ($existingMd.EndsWith("`n")) { "`n" } else { "`n`n" }
        Add-Content -Path $ClaudeMd -Value ($sep + $SectionBlock) -Encoding UTF8
        Write-Host "Appended Delegation & Shared Plans section to $ClaudeMd."
    } elseif ($UpdateClaudeMd) {
        $updatedMd = [regex]::Replace($existingMd, '(?ms)^## Delegation & Shared Plans\r?\n.*?(?=^## |\z)', ($SectionBlock.TrimEnd() + "`r`n`r`n"))
        Set-Content -Path $ClaudeMd -Value $updatedMd -Encoding UTF8 -NoNewline
        Write-Host "Updated Delegation & Shared Plans section in $ClaudeMd."
    } else {
        Write-Host "CLAUDE.md already contains Delegation & Shared Plans (pass -UpdateClaudeMd to overwrite)."
    }
}

Write-Host "Central plans root: $PlansRoot"
