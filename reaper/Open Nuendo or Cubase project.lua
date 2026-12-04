-- @description Open Nuendo or Cubase project (.npr / .cpr)
-- Converts the chosen project to .rpp next to it and opens the result in a project tab.
-- The converter lives in ~/Documents/Steinberg2Reaper.

local TITLE = "Открыть проект Nuendo / Cubase"
local converter = os.getenv("HOME") .. "/Documents/Steinberg2Reaper/steinberg2rpp.py"

local function fail(text) reaper.MB(text, TITLE, 0) end
local function exists(p) local f = io.open(p, "rb"); if f then f:close(); return true end return false end
local function quote(p) return '"' .. p .. '"' end

if not exists(converter) then return fail("Не найден конвертер:\n" .. converter) end

-- STEINBERG2RPP_FILE lets another script pass the file in without the dialog
local src = STEINBERG2RPP_FILE
if not src then
  local ok, chosen = reaper.GetUserFileNameForRead("", TITLE .. ": выберите .npr или .cpr", "")
  if not ok then return end
  src = chosen
end

local stem, ext = src:match("^(.*)%.([^%./]+)$")
ext = ext and ext:lower()
if ext ~= "npr" and ext ~= "cpr" then return fail("Нужен файл .npr или .cpr:\n" .. src) end
if src:find('"', 1, true) then return fail("Уберите кавычки из имени файла или папки:\n" .. src) end

local base = stem .. " (from " .. src:match("([^%.]+)$") .. ")"
local out, convert = base .. ".rpp", true
if exists(out) then
  local answer = reaper.MB("Этот проект уже конвертировали:\n" .. out ..
    "\n\nДа: открыть готовый .rpp (ваши правки в нём целы)." ..
    "\nНет: сконвертировать заново в новый файл.", TITLE, 3)
  if answer == 6 then convert = false
  elseif answer == 7 then
    local n = 2
    while exists(base .. " " .. n .. ".rpp") do n = n + 1 end
    out = base .. " " .. n .. ".rpp"
  else return end
end

if convert then
  local result = reaper.ExecProcess("/usr/bin/python3 " .. quote(converter) .. " " .. quote(src) ..
    " -o " .. quote(out), 180000)
  if not result then return fail("Конвертер не запустился или не уложился в 3 минуты.") end
  local code, text = result:match("^(%-?%d+)\n(.*)$")
  if code ~= "0" or not exists(out) then
    return fail("Не получилось сконвертировать:\n\n" .. (text or result):sub(-1500))
  end
  local missing = tonumber((text or ""):match("не найдено: (%d+)"))
  if missing and missing > 0 then
    fail("Не найдено аудиофайлов: " .. missing .. ". Список в отчёте рядом с .rpp.")
  end
end

local _, current = reaper.EnumProjects(-1)
if current ~= "" or reaper.CountTracks(0) > 0 then
  -- new project tab, so the open work stays as it is. The "project settings on new
  -- project" window is switched off just for this step, then the preference is put back
  local pref = reaper.SNM_GetIntConfigVar and reaper.SNM_GetIntConfigVar("newprojdo", -1) or -1
  if pref >= 0 then reaper.SNM_SetIntConfigVar("newprojdo", pref & ~2) end
  reaper.Main_OnCommand(40859, 0)
  if pref >= 0 then reaper.SNM_SetIntConfigVar("newprojdo", pref) end
end
reaper.Main_openProject(out)
reaper.SetExtState("reaper_mcp_script_result", "last_result", "opened: " .. out, false)
