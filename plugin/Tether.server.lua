-- Tether.server.lua
-- Studio plugin for Tether. Put this file in the Roblox Studio Plugins folder.
-- It keeps scripts in Studio and a local folder in sync through the Tether server.

local HttpService = game:GetService("HttpService")
local TweenService = game:GetService("TweenService")

-- The Tether installer fills in these three lines. Keep each one on its own
-- line, written exactly like this.
local TETHER_VERSION = "0.0.0"
local TETHER_TOKEN = ""
local TETHER_PORT = 34872

local DEBUG = false
local DEFAULT_ADDRESS = "127.0.0.1:" .. TETHER_PORT
local PAD = 16
local TOP_BAR = 48
local TAB_BAR = 48
local MASK = string.rep("•", 12)

-- Studio allows about 500 HTTP requests a minute, so scripts go in batches
-- and the plugin keeps itself under that limit.
local REQUEST_BUDGET = 400
local BATCH_FILES = 100
local BATCH_BYTES = 400000
-- More deletions than this at once must become a Review question, not an
-- action.  This matches BULK_DELETE_FILES in tether/server.py.
local BULK_DELETE_FILES = 20

local ACCENT = Color3.fromRGB(99, 102, 241)
local GREEN = Color3.fromRGB(34, 197, 94)
local AMBER = Color3.fromRGB(245, 158, 11)
local RED = Color3.fromRGB(239, 68, 68)

local SERVICES = {
	"ServerScriptService",
	"ReplicatedStorage",
	"ServerStorage",
	"StarterPlayer",
	"StarterGui",
	"StarterPack",
	"ReplicatedFirst",
	"Workspace",
}

local SERVICE_SET = {}
for _, serviceName in ipairs(SERVICES) do
	SERVICE_SET[serviceName] = true
end

local studio = settings().Studio
local running = true

local function debugLog(message)
	if DEBUG then
		print("[Tether] " .. tostring(message))
	end
end

local function trim(text)
	text = (text:gsub("^%s+", ""))
	return (text:gsub("%s+$", ""))
end

-- Address and key handling --------------------------------------------------

-- Accepts "host", "host:port", or a full "http://host:port/" and returns a
-- clean "host:port", or nil when the text isn't a usable address.
local function normalizeAddress(text)
	if type(text) ~= "string" then
		return nil
	end
	text = trim(text)
	text = (text:gsub("^https?://", ""))
	text = (text:gsub("/+$", ""))
	if text == "" then
		return nil
	end
	if not text:find(":", 1, true) then
		text = text .. ":" .. TETHER_PORT
	end
	if not text:match("^[%w%.%-]+:%d+$") then
		return nil
	end
	local port = tonumber(text:match(":(%d+)$"))
	if not port or port < 1 or port > 65535 then
		return nil
	end
	return text
end

local function isRemoteAddress(text)
	local host = string.lower(string.match(text, "^(.-):%d+$") or text)
	return host ~= "127.0.0.1" and host ~= "localhost"
end

-- The host without its port.  Ordinary messages never show ports; the
-- Settings field keeps the full address the user edits.
local function displayAddress(text)
	return (string.match(text, "^(.-):%d+$") or text)
end

local address = normalizeAddress(plugin:GetSetting("TetherAddress")) or DEFAULT_ADDRESS
local baseUrl = "http://" .. address
local notifyEnabled = plugin:GetSetting("TetherNotify") ~= false
local autoConnect = plugin:GetSetting("TetherAutoConnect") ~= false

local accessKey = plugin:GetSetting("TetherKey")
if type(accessKey) ~= "string" then
	accessKey = ""
end

-- The key to send.  This computer uses the key the installer wrote; another
-- computer uses the key typed into Settings.  Never send this computer's key
-- to a remote address, even when the key field is empty.
local function currentToken()
	if isRemoteAddress(address) then
		return accessKey
	end
	return TETHER_TOKEN
end

-- State ---------------------------------------------------------------------

local syncing = false
local syncToken = 0
local initialized = false
local serverDown = true
local serverFound = false
local problem = nil -- nil, "refused", or "blocked"
local linkState = nil
local hasBeenOnline = false
local lastRetry = 0
local lastHttpError = nil
local requestTimes = {}
local throttleLogged = false
local batchSupported = true
local activeTab = "sync"
local serverInfo = { project = "", folder = "", latest = "", version = "", place = "" }
-- One sync session per plugin instance (one Studio window).  Deliberately
-- not saved in plugin settings: two windows share those settings and would
-- collide.  The server lets only one session sync a folder at a time.
local sessionId = ""
do
	local okGuid, guid = pcall(function()
		return HttpService:GenerateGUID(false)
	end)
	if okGuid and type(guid) == "string" and guid ~= "" then
		sessionId = guid
	else
		sessionId = "session-" .. tostring(os.time())
	end
end

local connections = {}
local guiConnections = {}
local scriptConnections = {}
local ignoreSource = {}
local pathToScript = {}
local scriptToPath = {}
local keyToScript = {}
local keyToPath = {}
local createdFromDisk = setmetatable({}, { __mode = "k" })

-- Three-way sync state
local lastRevision = 0
local reviewItems = {}
-- Review cards remember which diffs the user opened, so a repeated
-- comparison does not close them.
local reviewPanels = {}
-- What the Sync tab says under the status words.
local syncStats = {
	total = 0,
	done = 0,
	scripts = 0,
	last = 0,
	place = "",
	confirmPlace = false,
	placePrompt = nil,
	busy = false,
	takeover = false,
	backingUp = false,
}
-- Local edits the server has not confirmed yet, keyed by script (writes and
-- renames) or path (deletes).  The queues above are emptied into a request;
-- these keys survive a failed one until a full comparison agrees again.
local unsent = {}
local bulkDelete = nil
local skippedScripts = 0
local skippedNames = {}
local serverEpoch = nil
-- Scripts moved out of the synced services: keep their disk files.
local excludedPaths = {}
-- Only one comparison may run at a time.
local reconciling = false
local loopErrorLogged = false
local reviewNoticeShown = false
local lastPortScan = 0
local pendingWrites = {}
local pendingRenames = {}
local pendingDeletes = {}
-- The path each script was last synced under.  Renaming a folder changes the
-- path of every script inside it without firing those scripts' own events,
-- so the flush compares against this map and sends a move instead of a new
-- file that would leave the old one behind.
local knownPaths = setmetatable({}, { __mode = "k" })
local flushScheduled = false
local movingFromDisk = setmetatable({}, { __mode = "k" })
local deletingFromDisk = setmetatable({}, { __mode = "k" })

local startSync, stopSync, selectTab
local applyDiskFile, deleteStudioScript, reconcileAll, resolveConflict, decideBulkDelete
local renderReview
-- Declared early because the activity feed above their definitions uses them.
local showToast, copyText, openScriptAt, backupNow


-- Script paths --------------------------------------------------------------

-- Name encoding -------------------------------------------------------------
-- Studio allows names that disks do not: "Foo?", a trailing dot, "CON",
-- and two names that differ only in case.  A name is turned into a safe,
-- reversible token so the same folder works on Windows, macOS, and Linux.
-- The rules here match tether/names.py exactly; tests/test_names.py runs this
-- block so the two copies cannot drift apart.
-- @names:begin
local NAME_UNSAFE = {}
local NAME_RESERVED = {}
local NAME_MAX_BYTES = 200

local function initNameSets()
	for _, char in ipairs({ "/", "\\", ":", "*", "?", '"', "<", ">", "|", "(", ")", "~" }) do
		NAME_UNSAFE[char] = true
	end
	local reserved = { "CON", "PRN", "AUX", "NUL", "CLOCK$", "CONIN$", "CONOUT$" }
	for number = 1, 9 do
		table.insert(reserved, "COM" .. number)
		table.insert(reserved, "LPT" .. number)
	end
	for _, word in ipairs(reserved) do
		NAME_RESERVED[word] = true
	end
end
initNameSets()

local function isReservedName(name)
	local first = string.match(name, "^([^%.]*)") or name
	return NAME_RESERVED[string.upper(first)] == true
end

local function encodeName(name)
	if type(name) ~= "string" or name == "" then
		return nil
	end
	-- Checked on the original name: "CON.server" is still the CON device.
	local reserved = isReservedName(name)
	local body, tail = string.match(name, "^(.-)([ .]*)$")
	local out = {}
	for index = 1, #body do
		local byte = string.byte(body, index)
		local char = string.char(byte)
		if byte < 32 or byte == 127 or NAME_UNSAFE[char] then
			table.insert(out, string.format("~%02X", byte))
		else
			table.insert(out, char)
		end
	end
	for index = 1, #tail do
		table.insert(out, string.format("~%02X", string.byte(tail, index)))
	end
	local encoded = table.concat(out)
	-- "Foo.server" would read as a Script named Foo, so escape that last dot.
	-- This runs after escaping so the marker itself is not escaped again.
	if string.sub(encoded, -7) == ".server" or string.sub(encoded, -7) == ".client" then
		encoded = string.sub(encoded, 1, #encoded - 7) .. "~2E" .. string.sub(encoded, -6)
	end
	if reserved then
		encoded = "~R" .. encoded
	end
	if #encoded > NAME_MAX_BYTES then
		return nil
	end
	return encoded
end

local function decodeName(encoded)
	if type(encoded) ~= "string" or encoded == "" then
		return nil
	end
	if string.sub(encoded, 1, 2) == "~R" then
		encoded = string.sub(encoded, 3)
	end
	return (string.gsub(encoded, "~(%x%x)", function(hex)
		return string.char(tonumber(hex, 16))
	end))
end
-- @names:end

local function isScript(instance)
	return instance:IsA("Script")
		or instance:IsA("LocalScript")
		or instance:IsA("ModuleScript")
end

local function getServiceFor(instance)
	local top = instance
	while top.Parent and top.Parent ~= game do
		top = top.Parent
	end
	if top.Parent == game and SERVICE_SET[top.Name] then
		return top
	end
	return nil
end

-- A project written with Rojo's ".luau" files keeps that extension.  The key
-- is the script instance, so the hint disappears with the script.
local languageHints = setmetatable({}, { __mode = "k" })

-- File names follow Rojo's convention:
--   Script -> Name.server.lua, LocalScript -> Name.client.lua, ModuleScript -> Name.lua
local function extensionFor(script)
	local language = languageHints[script] or "lua"
	if script:IsA("LocalScript") then
		return ".client." .. language
	end
	if script:IsA("ModuleScript") then
		return "." .. language
	end
	return ".server." .. language
end

-- Reads a file name back into its stem, class, and language.
local function scriptFileInfo(fileName)
	local stem = string.match(fileName, "^(.+)%.server%.luau$")
	if stem then
		return stem, "Script", "luau"
	end
	stem = string.match(fileName, "^(.+)%.server%.lua$")
	if stem then
		return stem, "Script", "lua"
	end
	stem = string.match(fileName, "^(.+)%.client%.luau$")
	if stem then
		return stem, "LocalScript", "luau"
	end
	stem = string.match(fileName, "^(.+)%.client%.lua$")
	if stem then
		return stem, "LocalScript", "lua"
	end
	stem = string.match(fileName, "^(.+)%.luau$")
	if stem then
		return stem, "ModuleScript", "luau"
	end
	stem = string.match(fileName, "^(.+)%.lua$")
	if stem then
		return stem, "ModuleScript", "lua"
	end
	return nil, nil, nil
end

-- The same script written as .lua or .luau has one key, so the two spellings
-- are never treated as two different scripts.
local function scriptKey(path)
	if type(path) ~= "string" then
		return nil
	end
	local head, name = string.match(path, "^(.*)/([^/]+)$")
	if not head then
		name = path
		head = ""
	end
	local stem, className = scriptFileInfo(name)
	if not stem then
		return nil
	end
	local kind = "module"
	if className == "Script" then
		kind = "server"
	elseif className == "LocalScript" then
		kind = "client"
	end
	if head == "" then
		return stem .. "|" .. kind
	end
	return head .. "/" .. stem .. "|" .. kind
end

-- Splits a script's path into its folder part, its name, and its extension,
-- for example "StarterGui/Menu (ScreenGui)/", "Click", ".client.lua".
local function buildPathParts(script)
	local service = getServiceFor(script)
	if not service then
		return nil
	end

	local serviceName = encodeName(service.Name)
	if not serviceName then
		return nil
	end
	local segments = { serviceName }

	local chain = {}
	local node = script.Parent
	while node and node ~= service do
		table.insert(chain, 1, node)
		node = node.Parent
	end

	for _, ancestor in ipairs(chain) do
		local name = encodeName(ancestor.Name)
		if not name then
			return nil
		end
		-- GUI ancestors get a "Name (ClassName)" folder; other objects do not.
		if ancestor:IsA("GuiObject") or ancestor:IsA("LayerCollector") then
			name = name .. " (" .. ancestor.ClassName .. ")"
		end
		table.insert(segments, name)
	end

	local stem = encodeName(script.Name)
	if not stem then
		return nil
	end
	return table.concat(segments, "/") .. "/", stem, extensionFor(script)
end

-- Rebuilds every mapping.  A script whose name cannot be encoded is counted
-- in "skipped" so the caller can warn instead of silently losing it.
local function refreshMapping()
	local newPathToScript = {}
	local newScriptToPath = {}
	local newKeyToScript = {}
	local newKeyToPath = {}
	local skipped = 0
	local skippedNames = {}
	-- Case-insensitive names would merge on Windows and macOS, so the later
	-- one is suffixed just like an exact duplicate.
	local usedCase = {}

	for _, serviceName in ipairs(SERVICES) do
		local service = game:FindService(serviceName)
		if service then
			for _, instance in ipairs(service:GetDescendants()) do
				if isScript(instance) then
					local folder, stem, extension = buildPathParts(instance)
					if folder then
						local path = folder .. stem .. extension
						local suffix = 2
						while newPathToScript[path] or usedCase[string.lower(path)] do
							-- The number goes before the extension, so the
							-- kind of script is still clear from the name.
							path = folder .. stem .. "_" .. suffix .. extension
							suffix += 1
						end
						usedCase[string.lower(path)] = true
						newPathToScript[path] = instance
						newScriptToPath[instance] = path
						local key = scriptKey(path)
						if key and not newKeyToScript[key] then
							newKeyToScript[key] = instance
							newKeyToPath[key] = path
						end
					else
						skipped += 1
						local ok, name = pcall(function()
							return instance:GetFullName()
						end)
						table.insert(skippedNames, ok and name or instance.Name)
					end
				end
			end
		end
	end

	pathToScript = newPathToScript
	scriptToPath = newScriptToPath
	keyToScript = newKeyToScript
	keyToPath = newKeyToPath
	return skipped, skippedNames
end

-- Finds the Studio script that a server path refers to, even when its file
-- uses the other extension (".luau" on disk, ".lua" in Studio).
local function findScriptByPath(path)
	local target = pathToScript[path]
	if target and target.Parent then
		return target
	end
	local key = scriptKey(path)
	if not key then
		return nil
	end
	local known = keyToScript[key]
	if known and known.Parent then
		return known
	end
	for script, mapped in pairs(scriptToPath) do
		if script.Parent and scriptKey(mapped) == key then
			return script
		end
	end
	return nil
end

-- Diff preview --------------------------------------------------------------
-- The Review tab shows a small unified diff, so a conflict can be judged
-- without opening both copies.  Only changed lines and a little context are
-- shown, so a large script stays readable.  This block has no Roblox
-- dependencies; tests/test_diff.py runs it with a plain Lua interpreter.

-- @diff:begin
local diff = {
	context = 2, -- unchanged lines kept around a change
	maxRows = 40, -- rows shown before the middle is folded away
	lineLimit = 300, -- characters shown from one line
}

-- Splits text into lines.  Windows and old Mac line endings count as
-- newlines, and a trailing newline does not make a last, empty line.
function diff.split(text)
	local lines = {}
	if type(text) ~= "string" or text == "" then
		return lines
	end
	text = string.gsub(text, "\r\n", "\n")
	text = string.gsub(text, "\r", "\n")
	local start = 1
	while true do
		local stop = string.find(text, "\n", start, true)
		if not stop then
			table.insert(lines, string.sub(text, start))
			break
		end
		table.insert(lines, string.sub(text, start, stop - 1))
		start = stop + 1
	end
	if #lines > 0 and lines[#lines] == "" and string.sub(text, -1) == "\n" then
		table.remove(lines)
	end
	return lines
end

-- Makes text safe for a RichText label: code is shown, never interpreted.
function diff.escape(text)
	text = string.gsub(tostring(text), "&", "&amp;")
	text = string.gsub(text, "<", "&lt;")
	text = string.gsub(text, ">", "&gt;")
	return text
end

-- Keeps one very long line from taking over the window.
function diff.clip(text, limit)
	limit = limit or diff.lineLimit
	if #text <= limit then
		return text
	end
	return string.sub(text, 1, limit) .. " ..."
end

-- Compares two texts and returns { rows, added, removed, hidden }.
-- A row is { kind = "same", "disk", "studio", or "skip", text = "..." }.
-- Lines only on disk are "disk" (drawn with "-"); lines only in Studio are
-- "studio" (drawn with "+"); "skip" carries how many rows were folded away.
function diff.build(diskText, studioText, context, maxRows)
	context = context or diff.context
	maxRows = maxRows or diff.maxRows
	local disk = diff.split(diskText)
	local studio = diff.split(studioText)

	-- Equal lines at the top and bottom need no colour, so trim them first.
	local shortest = math.min(#disk, #studio)
	local prefix = 0
	while prefix < shortest and disk[prefix + 1] == studio[prefix + 1] do
		prefix = prefix + 1
	end
	local suffix = 0
	while suffix < shortest - prefix and disk[#disk - suffix] == studio[#studio - suffix] do
		suffix = suffix + 1
	end

	local removed = {}
	for index = prefix + 1, #disk - suffix do
		table.insert(removed, disk[index])
	end
	local added = {}
	for index = prefix + 1, #studio - suffix do
		table.insert(added, studio[index])
	end

	local rows = {}
	if #removed == 0 and #added == 0 then
		return { rows = rows, added = 0, removed = 0, hidden = 0 }
	end

	for index = math.max(1, prefix - context + 1), prefix do
		table.insert(rows, { kind = "same", text = disk[index] })
	end

	local middle = {}
	for _, text in ipairs(removed) do
		table.insert(middle, { kind = "disk", text = text })
	end
	for _, text in ipairs(added) do
		table.insert(middle, { kind = "studio", text = text })
	end

	local hidden = 0
	local headShown = math.min(prefix, context)
	local tailShown = math.min(suffix, context)
	local budget = maxRows - headShown - tailShown
	if budget < 2 then
		budget = 2
	end
	if #middle > budget then
		-- Keep the start and the end of the change; fold the rest into one
		-- "skip" row so the card stays a sensible size.
		local top = math.ceil(budget / 2)
		local bottom = budget - top
		hidden = #middle - top - bottom
		local kept = {}
		for index = 1, top do
			table.insert(kept, middle[index])
		end
		table.insert(kept, { kind = "skip", count = hidden })
		for index = #middle - bottom + 1, #middle do
			table.insert(kept, middle[index])
		end
		middle = kept
	end
	for _, row in ipairs(middle) do
		table.insert(rows, row)
	end
	for index = #disk - suffix + 1, #disk - suffix + tailShown do
		table.insert(rows, { kind = "same", text = disk[index] })
	end
	return { rows = rows, added = #added, removed = #removed, hidden = hidden }
end
-- @diff:end

-- Theme and widgets ---------------------------------------------------------

local palette = {}
local themed = {}
local buttons = {}
local switches = {}
local tabButtons = {}
local logRows = {}
local logId = 0
local ui = {}

local function computePalette()
	local theme = studio.Theme
	local bg = theme:GetColor(Enum.StudioStyleGuideColor.MainBackground)
	local luminance = bg.R * 0.299 + bg.G * 0.587 + bg.B * 0.114
	local dark = luminance < 0.5
	local white = Color3.new(1, 1, 1)
	local black = Color3.new(0, 0, 0)
	palette = {
		bg = bg,
		bar = dark and bg:Lerp(black, 0.12) or bg:Lerp(black, 0.04),
		card = dark and bg:Lerp(white, 0.05) or bg:Lerp(black, 0.03),
		border = dark and bg:Lerp(white, 0.14) or bg:Lerp(black, 0.12),
		track = dark and bg:Lerp(white, 0.22) or bg:Lerp(black, 0.22),
		text = theme:GetColor(Enum.StudioStyleGuideColor.MainText),
		sub = theme:GetColor(Enum.StudioStyleGuideColor.SubText),
		dim = theme:GetColor(Enum.StudioStyleGuideColor.DimmedText),
		accent = ACCENT,
		accentText = white,
		green = GREEN,
		amber = AMBER,
		red = RED,
	}
end

local function addTheme(instance, property, key)
	table.insert(themed, { instance = instance, property = property, key = key })
	instance[property] = palette[key]
end

local function connectGui(signal, handler)
	table.insert(guiConnections, signal:Connect(handler))
end

local function corner(parent, radius)
	local item = Instance.new("UICorner")
	item.CornerRadius = UDim.new(0, radius)
	item.Parent = parent
	return item
end

local function stroke(parent)
	local item = Instance.new("UIStroke")
	item.Thickness = 1
	item.ApplyStrokeMode = Enum.ApplyStrokeMode.Border
	item.Parent = parent
	addTheme(item, "Color", "border")
	return item
end

local function padding(parent, top, right, bottom, left)
	local item = Instance.new("UIPadding")
	item.PaddingTop = UDim.new(0, top)
	item.PaddingRight = UDim.new(0, right)
	item.PaddingBottom = UDim.new(0, bottom)
	item.PaddingLeft = UDim.new(0, left)
	item.Parent = parent
	return item
end

local function listLayout(parent, direction, gap)
	local item = Instance.new("UIListLayout")
	item.FillDirection = direction
	item.Padding = UDim.new(0, gap)
	item.SortOrder = Enum.SortOrder.LayoutOrder
	item.Parent = parent
	return item
end

local function makeLabel(parent, text, textSize, font, colorKey)
	local item = Instance.new("TextLabel")
	item.BackgroundTransparency = 1
	item.BorderSizePixel = 0
	item.Font = font or Enum.Font.BuilderSans
	item.TextSize = textSize or 14
	item.Text = text
	item.TextXAlignment = Enum.TextXAlignment.Left
	item.TextYAlignment = Enum.TextYAlignment.Center
	item.Parent = parent
	addTheme(item, "TextColor3", colorKey or "text")
	return item
end

local function makeCard(parent)
	local item = Instance.new("Frame")
	item.BorderSizePixel = 0
	item.Parent = parent
	corner(item, 10)
	stroke(item)
	addTheme(item, "BackgroundColor3", "card")
	return item
end

local function makeDivider(parent)
	local item = Instance.new("Frame")
	item.BorderSizePixel = 0
	item.Size = UDim2.new(1, 0, 0, 1)
	item.Parent = parent
	addTheme(item, "BackgroundColor3", "border")
	return item
end

-- A rounded text field with a border that lights up while typing.
local function makeInput(parent, placeholder, text, height)
	local frame = Instance.new("Frame")
	frame.Size = UDim2.new(1, 0, 0, height or 36)
	frame.BorderSizePixel = 0
	frame.Parent = parent
	corner(frame, 8)
	addTheme(frame, "BackgroundColor3", "bg")
	local frameStroke = stroke(frame)

	local box = Instance.new("TextBox")
	box.BackgroundTransparency = 1
	box.BorderSizePixel = 0
	box.Position = UDim2.fromOffset(10, 0)
	box.Size = UDim2.new(1, -66, 1, 0)
	box.Font = Enum.Font.BuilderSans
	box.TextSize = 14
	box.TextXAlignment = Enum.TextXAlignment.Left
	box.ClearTextOnFocus = false
	box.PlaceholderText = placeholder
	box.Text = text
	box.Parent = frame
	addTheme(box, "TextColor3", "text")
	addTheme(box, "PlaceholderColor3", "dim")
	return frame, box, frameStroke
end

local function refreshButton(state, animate)
	local bg, bgTransparency, fg
	local down = state.down and not state.disabled
	local hover = state.hover and not state.disabled

	if state.style == "primary" then
		bg, bgTransparency, fg = palette.accent, 0, palette.accentText
		if down then
			bg = bg:Lerp(Color3.new(0, 0, 0), 0.15)
		elseif hover then
			bg = bg:Lerp(Color3.new(1, 1, 1), 0.12)
		end
		if state.disabled then
			bgTransparency = 0.5
		end
	elseif state.style == "secondary" then
		bg, bgTransparency, fg = palette.card, 0, palette.text
		if down then
			bg = bg:Lerp(palette.text, 0.14)
		elseif hover then
			bg = bg:Lerp(palette.text, 0.07)
		end
	else
		bg, bgTransparency, fg = palette.text, 1, palette.sub
		if down then
			bgTransparency, fg = 0.85, palette.text
		elseif hover then
			bgTransparency, fg = 0.92, palette.text
		end
	end

	state.stroke.Enabled = state.style == "secondary"
	state.stroke.Color = palette.border

	local goal = {
		BackgroundColor3 = bg,
		BackgroundTransparency = bgTransparency,
		TextColor3 = fg,
		TextTransparency = state.disabled and 0.55 or 0,
	}
	if animate then
		TweenService:Create(
			state.button,
			TweenInfo.new(0.12, Enum.EasingStyle.Quad, Enum.EasingDirection.Out),
			goal
		):Play()
	else
		for property, value in pairs(goal) do
			state.button[property] = value
		end
	end
end

local function setButtonState(state, style, disabled)
	if state.style ~= style or state.disabled ~= disabled then
		state.style = style
		state.disabled = disabled
		refreshButton(state, true)
	end
end

local function makeButton(parent, text, style, textSize)
	local button = Instance.new("TextButton")
	button.AutoButtonColor = false
	button.BorderSizePixel = 0
	button.Font = Enum.Font.BuilderSansMedium
	button.TextSize = textSize or 14
	button.Text = text
	button.Parent = parent
	corner(button, 8)

	local buttonStroke = Instance.new("UIStroke")
	buttonStroke.Thickness = 1
	buttonStroke.ApplyStrokeMode = Enum.ApplyStrokeMode.Border
	buttonStroke.Parent = button

	local state = {
		button = button,
		stroke = buttonStroke,
		style = style,
		hover = false,
		down = false,
		disabled = false,
	}
	table.insert(buttons, state)

	connectGui(button.MouseEnter, function()
		state.hover = true
		refreshButton(state, true)
	end)
	connectGui(button.MouseLeave, function()
		state.hover = false
		state.down = false
		refreshButton(state, true)
	end)
	connectGui(button.MouseButton1Down, function()
		state.down = true
		refreshButton(state, true)
	end)
	connectGui(button.MouseButton1Up, function()
		state.down = false
		refreshButton(state, true)
	end)

	refreshButton(state, false)
	return button, state
end

local function refreshSwitch(item, animate)
	local on = item.value
	local trackColor = on and palette.accent or palette.track
	local knobPosition = on and UDim2.new(1, -21, 0.5, 0) or UDim2.new(0, 3, 0.5, 0)
	if animate then
		local info = TweenInfo.new(0.15, Enum.EasingStyle.Quad, Enum.EasingDirection.Out)
		TweenService:Create(item.track, info, { BackgroundColor3 = trackColor }):Play()
		TweenService:Create(item.knob, info, { Position = knobPosition }):Play()
	else
		item.track.BackgroundColor3 = trackColor
		item.knob.Position = knobPosition
	end
end

-- A toggle. Set item.onChange to react to clicks.
local function makeSwitch(parent, initial)
	local track = Instance.new("TextButton")
	track.Text = ""
	track.AutoButtonColor = false
	track.BorderSizePixel = 0
	track.Size = UDim2.fromOffset(40, 24)
	track.Parent = parent
	corner(track, 12)

	local knob = Instance.new("Frame")
	knob.AnchorPoint = Vector2.new(0, 0.5)
	knob.Size = UDim2.fromOffset(18, 18)
	knob.BorderSizePixel = 0
	knob.BackgroundColor3 = Color3.new(1, 1, 1)
	knob.Parent = track
	corner(knob, 9)

	local item = { track = track, knob = knob, value = initial, onChange = nil }
	table.insert(switches, item)
	connectGui(track.MouseButton1Click, function()
		item.value = not item.value
		refreshSwitch(item, true)
		if item.onChange then
			item.onChange(item.value)
		end
	end)
	refreshSwitch(item, false)
	return item
end

-- Window --------------------------------------------------------------------

computePalette()

local widgetInfo = DockWidgetPluginGuiInfo.new(
	Enum.InitialDockState.Float,
	false,
	false,
	340,
	520,
	240,
	260
)
local widget = plugin:CreateDockWidgetPluginGui("Tether", widgetInfo)
widget.Title = "Tether"
widget.ZIndexBehavior = Enum.ZIndexBehavior.Sibling

local function buildUi()
	local root = Instance.new("Frame")
	root.Name = "Root"
	root.Size = UDim2.fromScale(1, 1)
	root.BorderSizePixel = 0
	root.Parent = widget
	addTheme(root, "BackgroundColor3", "bg")
	ui.root = root

	-- Top bar: name, project, version
	do
		local topBar = Instance.new("Frame")
		topBar.Name = "TopBar"
		topBar.BackgroundTransparency = 1
		topBar.Size = UDim2.new(1, 0, 0, TOP_BAR)
		topBar.Parent = root

		local left = Instance.new("Frame")
		left.BackgroundTransparency = 1
		left.AnchorPoint = Vector2.new(0, 0.5)
		left.Position = UDim2.new(0, PAD, 0.5, 2)
		left.Size = UDim2.fromOffset(0, 28)
		left.AutomaticSize = Enum.AutomaticSize.X
		left.Parent = topBar
		local leftLayout = listLayout(left, Enum.FillDirection.Horizontal, 8)
		leftLayout.VerticalAlignment = Enum.VerticalAlignment.Center

		local title = makeLabel(left, "Tether", 18, Enum.Font.BuilderSansBold, "text")
		title.AutomaticSize = Enum.AutomaticSize.XY
		title.LayoutOrder = 1

		local pill = Instance.new("TextButton")
		pill.AutoButtonColor = false
		pill.BorderSizePixel = 0
		pill.Size = UDim2.fromOffset(0, 26)
		pill.AutomaticSize = Enum.AutomaticSize.X
		pill.Font = Enum.Font.BuilderSansMedium
		pill.TextSize = 12
		pill.Text = ""
		pill.TextTruncate = Enum.TextTruncate.AtEnd
		pill.Visible = false
		pill.LayoutOrder = 2
		pill.Parent = left
		corner(pill, 13)
		stroke(pill)
		padding(pill, 0, 10, 0, 10)
		addTheme(pill, "BackgroundColor3", "card")
		addTheme(pill, "TextColor3", "sub")
		local pillLimit = Instance.new("UISizeConstraint")
		pillLimit.MaxSize = Vector2.new(150, 26)
		pillLimit.Parent = pill

		local version = makeLabel(topBar, "v" .. TETHER_VERSION, 11, nil, "dim")
		version.AnchorPoint = Vector2.new(1, 0.5)
		version.Position = UDim2.new(1, -PAD, 0.5, 2)
		version.Size = UDim2.fromOffset(0, 0)
		version.AutomaticSize = Enum.AutomaticSize.XY
		version.TextXAlignment = Enum.TextXAlignment.Right

		ui.projectPill = pill
		ui.version = version
	end

	-- Tab bar
	do
		local tabBar = Instance.new("Frame")
		tabBar.Name = "TabBar"
		tabBar.AnchorPoint = Vector2.new(0, 1)
		tabBar.Position = UDim2.fromScale(0, 1)
		tabBar.Size = UDim2.new(1, 0, 0, TAB_BAR)
		tabBar.BorderSizePixel = 0
		tabBar.Parent = root
		addTheme(tabBar, "BackgroundColor3", "bar")
		makeDivider(tabBar)

		local specs = {
			{ "sync", "Sync" },
			{ "review", "Review" },
			{ "activity", "Activity" },
			{ "settings", "Settings" },
		}
		local tabCount = #specs
		for index, spec in ipairs(specs) do
			local button = Instance.new("TextButton")
			button.BackgroundTransparency = 1
			button.BorderSizePixel = 0
			button.AutoButtonColor = false
			button.Size = UDim2.new(1 / tabCount, 0, 1, 0)
			button.Position = UDim2.new((index - 1) / tabCount, 0, 0, 0)
			button.Font = Enum.Font.BuilderSansMedium
			button.TextSize = 12
			button.Text = spec[2]
			-- "Review (100)" is wider than a tab at the minimum window size.
			-- Shorten the label instead of letting it spill over the tab bar.
			button.TextTruncate = Enum.TextTruncate.AtEnd
			button.Parent = tabBar

			local line = Instance.new("Frame")
			line.BorderSizePixel = 0
			line.Size = UDim2.new(1, 0, 0, 2)
			line.Visible = false
			line.Parent = button
			addTheme(line, "BackgroundColor3", "accent")

			tabButtons[spec[1]] = { button = button, line = line }
			connectGui(button.MouseButton1Click, function()
				selectTab(spec[1])
			end)
		end
	end

	-- Pages
	local pagesHolder = Instance.new("Frame")
	pagesHolder.Name = "Pages"
	pagesHolder.BackgroundTransparency = 1
	pagesHolder.Position = UDim2.fromOffset(0, TOP_BAR)
	pagesHolder.Size = UDim2.new(1, 0, 1, -(TOP_BAR + TAB_BAR))
	pagesHolder.ClipsDescendants = true
	pagesHolder.Parent = root
	ui.pagesHolder = pagesHolder
	ui.pages = {}

	local function newPage(name)
		local page = Instance.new("Frame")
		page.Name = name
		page.BackgroundTransparency = 1
		page.Size = UDim2.fromScale(1, 1)
		page.Visible = false
		page.Parent = pagesHolder
		ui.pages[name] = page
		return page
	end

	-- Sync page: status ring, status words, connect button
	do
		local page = newPage("sync")

		local column = Instance.new("Frame")
		column.Name = "Column"
		column.BackgroundTransparency = 1
		column.AnchorPoint = Vector2.new(0.5, 0.5)
		column.Position = UDim2.fromScale(0.5, 0.5)
		column.Size = UDim2.new(1, -PAD * 2, 0, 0)
		column.AutomaticSize = Enum.AutomaticSize.Y
		column.Parent = page
		local limit = Instance.new("UISizeConstraint")
		limit.MaxSize = Vector2.new(380, math.huge)
		limit.Parent = column
		local columnLayout = listLayout(column, Enum.FillDirection.Vertical, 6)
		columnLayout.HorizontalAlignment = Enum.HorizontalAlignment.Center

		local ringHolder = Instance.new("Frame")
		ringHolder.Name = "RingHolder"
		ringHolder.BackgroundTransparency = 1
		ringHolder.Size = UDim2.fromOffset(120, 120)
		ringHolder.LayoutOrder = 1
		ringHolder.Parent = column

		local function circle(size, transparency)
			local item = Instance.new("Frame")
			item.AnchorPoint = Vector2.new(0.5, 0.5)
			item.Position = UDim2.fromScale(0.5, 0.5)
			item.Size = UDim2.fromOffset(size, size)
			item.BorderSizePixel = 0
			item.BackgroundTransparency = transparency
			item.Parent = ringHolder
			corner(item, 999)
			return item
		end
		local glowOuter = circle(100, 0.95)
		local glowInner = circle(90, 0.9)
		local ring = circle(80, 1)
		local ringStroke = Instance.new("UIStroke")
		ringStroke.Thickness = 3
		ringStroke.ApplyStrokeMode = Enum.ApplyStrokeMode.Border
		ringStroke.Parent = ring

		local iconHolder = Instance.new("Frame")
		iconHolder.BackgroundTransparency = 1
		iconHolder.AnchorPoint = Vector2.new(0.5, 0.5)
		iconHolder.Position = UDim2.fromScale(0.5, 0.5)
		iconHolder.Size = UDim2.fromOffset(34, 34)
		iconHolder.Parent = ring

		-- The status icon is drawn from simple shapes so it needs no images.
		local parts = {}
		local function shape(name, size, position, rotation)
			local piece = Instance.new("Frame")
			piece.AnchorPoint = Vector2.new(0.5, 0.5)
			piece.Size = size
			piece.Position = position
			piece.Rotation = rotation or 0
			piece.BorderSizePixel = 0
			piece.Visible = false
			piece.Parent = iconHolder
			corner(piece, 999)
			parts[name] = piece
		end
		shape("checkShort", UDim2.fromScale(0.16, 0.36), UDim2.fromScale(0.30, 0.62), -45)
		shape("checkLong", UDim2.fromScale(0.16, 0.70), UDim2.fromScale(0.60, 0.50), 45)
		shape("dot1", UDim2.fromScale(0.17, 0.17), UDim2.fromScale(0.20, 0.50))
		shape("dot2", UDim2.fromScale(0.17, 0.17), UDim2.fromScale(0.50, 0.50))
		shape("dot3", UDim2.fromScale(0.17, 0.17), UDim2.fromScale(0.80, 0.50))
		shape("barA", UDim2.fromScale(0.17, 0.60), UDim2.fromScale(0.33, 0.50))
		shape("barB", UDim2.fromScale(0.17, 0.60), UDim2.fromScale(0.67, 0.50))
		shape("dotBig", UDim2.fromScale(0.34, 0.34), UDim2.fromScale(0.50, 0.50))

		local bang = Instance.new("TextLabel")
		bang.BackgroundTransparency = 1
		bang.Size = UDim2.fromScale(1, 1)
		bang.Font = Enum.Font.BuilderSansBold
		bang.Text = "!"
		bang.TextScaled = true
		bang.Visible = false
		bang.Parent = iconHolder
		parts.bang = bang

		local statusLabel = makeLabel(column, "", 24, Enum.Font.BuilderSansBold, "text")
		statusLabel.Size = UDim2.new(1, 0, 0, 32)
		statusLabel.TextXAlignment = Enum.TextXAlignment.Center
		statusLabel.TextTruncate = Enum.TextTruncate.AtEnd
		statusLabel.LayoutOrder = 2

		local detailLabel = makeLabel(column, "", 13, nil, "sub")
		detailLabel.Size = UDim2.new(1, 0, 0, 0)
		detailLabel.AutomaticSize = Enum.AutomaticSize.Y
		detailLabel.TextXAlignment = Enum.TextXAlignment.Center
		detailLabel.TextYAlignment = Enum.TextYAlignment.Top
		detailLabel.TextWrapped = true
		detailLabel.LayoutOrder = 3

		-- One calm line with progress or the last sync time.
		local statsLabel = makeLabel(column, "", 12, nil, "dim")
		statsLabel.Size = UDim2.new(1, 0, 0, 0)
		statsLabel.AutomaticSize = Enum.AutomaticSize.Y
		statsLabel.TextXAlignment = Enum.TextXAlignment.Center
		statsLabel.TextTruncate = Enum.TextTruncate.AtEnd
		statsLabel.LayoutOrder = 4

		local buttonHolder = Instance.new("Frame")
		buttonHolder.BackgroundTransparency = 1
		buttonHolder.Size = UDim2.new(1, 0, 0, 68)
		buttonHolder.LayoutOrder = 5
		buttonHolder.Parent = column

		local connectButton, connectState = makeButton(buttonHolder, "Connect", "primary", 14)
		connectButton.Position = UDim2.fromOffset(0, 24)
		connectButton.Size = UDim2.new(1, 0, 0, 44)

		local takeoverButton = makeButton(column, "Take over", "secondary", 13)
		takeoverButton.Size = UDim2.new(1, 0, 0, 36)
		takeoverButton.LayoutOrder = 6
		takeoverButton.Visible = false

		ui.ringHolder = ringHolder
		ui.ring = ring
		ui.ringStroke = ringStroke
		ui.glowInner = glowInner
		ui.glowOuter = glowOuter
		ui.iconHolder = iconHolder
		ui.glyphParts = parts
		ui.statusLabel = statusLabel
		ui.detailLabel = detailLabel
		ui.statsLabel = statsLabel
		ui.connectButton = connectButton
		ui.connectState = connectState
		ui.takeoverButton = takeoverButton
	end

	-- Activity page: the live feed
	do
		local page = newPage("activity")

		local headerRow = Instance.new("Frame")
		headerRow.BackgroundTransparency = 1
		headerRow.Position = UDim2.fromOffset(PAD, 4)
		headerRow.Size = UDim2.new(1, -PAD * 2, 0, 36)
		headerRow.Parent = page

		local title = makeLabel(headerRow, "Activity", 16, Enum.Font.BuilderSansBold, "text")
		title.Size = UDim2.new(0.4, 0, 1, 0)

		local actions = Instance.new("Frame")
		actions.BackgroundTransparency = 1
		actions.AnchorPoint = Vector2.new(1, 0.5)
		actions.Position = UDim2.new(1, 0, 0.5, 0)
		actions.Size = UDim2.fromOffset(0, 32)
		actions.AutomaticSize = Enum.AutomaticSize.X
		actions.Parent = headerRow
		local actionsLayout = listLayout(actions, Enum.FillDirection.Horizontal, 4)
		actionsLayout.VerticalAlignment = Enum.VerticalAlignment.Center

		local syncAllButton, syncAllState = makeButton(actions, "Sync all", "ghost", 13)
		syncAllButton.Size = UDim2.fromOffset(72, 32)
		syncAllButton.LayoutOrder = 1

		local clearButton = makeButton(actions, "Clear", "ghost", 13)
		clearButton.Size = UDim2.fromOffset(52, 32)
		clearButton.LayoutOrder = 2

		local scroll = Instance.new("ScrollingFrame")
		scroll.Name = "List"
		scroll.BackgroundTransparency = 1
		scroll.BorderSizePixel = 0
		scroll.Position = UDim2.fromOffset(0, 44)
		scroll.Size = UDim2.new(1, 0, 1, -44)
		scroll.ScrollBarThickness = 4
		scroll.CanvasSize = UDim2.new()
		scroll.AutomaticCanvasSize = Enum.AutomaticSize.Y
		scroll.ScrollingDirection = Enum.ScrollingDirection.Y
		scroll.Parent = page
		addTheme(scroll, "ScrollBarImageColor3", "dim")
		padding(scroll, 0, PAD, 8, PAD)
		listLayout(scroll, Enum.FillDirection.Vertical, 0)

		local empty = makeLabel(page, "Nothing yet. Changes will show up here.", 13, nil, "dim")
		empty.Position = UDim2.fromOffset(0, 44)
		empty.Size = UDim2.new(1, 0, 1, -44)
		empty.TextXAlignment = Enum.TextXAlignment.Center
		empty.TextWrapped = true

		ui.syncAllButton = syncAllButton
		ui.syncAllState = syncAllState
		ui.clearButton = clearButton
		ui.logScroll = scroll
		ui.emptyLabel = empty
	end

	-- Review page: changes Tether will not make without a decision
	do
		local page = newPage("review")

		local title = makeLabel(page, "Review", 16, Enum.Font.BuilderSansBold, "text")
		title.Position = UDim2.fromOffset(PAD, 4)
		title.Size = UDim2.new(1, -PAD * 2, 0, 24)

		local subtitle = makeLabel(
			page,
			"Tether won't overwrite either side until you choose.",
			12,
			nil,
			"dim"
		)
		subtitle.Position = UDim2.fromOffset(PAD, 28)
		subtitle.Size = UDim2.new(1, -PAD * 2, 0, 18)
		subtitle.TextTruncate = Enum.TextTruncate.AtEnd

		local scroll = Instance.new("ScrollingFrame")
		scroll.Name = "List"
		scroll.BackgroundTransparency = 1
		scroll.BorderSizePixel = 0
		scroll.Position = UDim2.fromOffset(0, 52)
		scroll.Size = UDim2.new(1, 0, 1, -52)
		scroll.ScrollBarThickness = 4
		scroll.CanvasSize = UDim2.new()
		scroll.AutomaticCanvasSize = Enum.AutomaticSize.Y
		scroll.ScrollingDirection = Enum.ScrollingDirection.Y
		scroll.Parent = page
		addTheme(scroll, "ScrollBarImageColor3", "dim")
		padding(scroll, 0, PAD, 8, PAD)
		listLayout(scroll, Enum.FillDirection.Vertical, 8)

		local empty = makeLabel(page, "Nothing needs your attention.", 13, nil, "dim")
		empty.Position = UDim2.fromOffset(0, 52)
		empty.Size = UDim2.new(1, 0, 1, -52)
		empty.TextXAlignment = Enum.TextXAlignment.Center
		empty.TextWrapped = true

		ui.reviewScroll = scroll
		ui.reviewEmpty = empty
	end

	-- Settings page: address, key, toggles, project
	do
		local page = newPage("settings")

		local scroll = Instance.new("ScrollingFrame")
		scroll.Name = "Scroll"
		scroll.BackgroundTransparency = 1
		scroll.BorderSizePixel = 0
		scroll.Size = UDim2.fromScale(1, 1)
		scroll.ScrollBarThickness = 4
		scroll.CanvasSize = UDim2.new()
		scroll.AutomaticCanvasSize = Enum.AutomaticSize.Y
		scroll.ScrollingDirection = Enum.ScrollingDirection.Y
		scroll.Parent = page
		addTheme(scroll, "ScrollBarImageColor3", "dim")

		local column = Instance.new("Frame")
		column.BackgroundTransparency = 1
		column.AnchorPoint = Vector2.new(0.5, 0)
		column.Position = UDim2.new(0.5, 0, 0, 0)
		column.Size = UDim2.new(1, -PAD * 2, 0, 0)
		column.AutomaticSize = Enum.AutomaticSize.Y
		column.Parent = scroll
		local limit = Instance.new("UISizeConstraint")
		limit.MaxSize = Vector2.new(520, math.huge)
		limit.Parent = column
		padding(column, 8, 0, 20, 0)
		listLayout(column, Enum.FillDirection.Vertical, 14)

		-- Server address
		local addressBlock = Instance.new("Frame")
		addressBlock.BackgroundTransparency = 1
		addressBlock.Size = UDim2.new(1, 0, 0, 56)
		addressBlock.LayoutOrder = 1
		addressBlock.Parent = column

		local addressTitle = makeLabel(addressBlock, "Server address", 12, Enum.Font.BuilderSansMedium, "dim")
		addressTitle.Size = UDim2.new(1, 0, 0, 14)

		local addressFrame, addressBox, addressStroke = makeInput(addressBlock, DEFAULT_ADDRESS, address, 36)
		addressFrame.Position = UDim2.fromOffset(0, 20)

		local resetButton = makeButton(addressFrame, "Reset", "ghost", 12)
		resetButton.AnchorPoint = Vector2.new(1, 0.5)
		resetButton.Position = UDim2.new(1, -4, 0.5, 0)
		resetButton.Size = UDim2.fromOffset(48, 28)
		resetButton.Visible = address ~= DEFAULT_ADDRESS

		-- Access key (only shown for an address that isn't this computer)
		local keyBlock = Instance.new("Frame")
		keyBlock.BackgroundTransparency = 1
		keyBlock.Size = UDim2.new(1, 0, 0, 82)
		keyBlock.LayoutOrder = 2
		keyBlock.Visible = false
		keyBlock.Parent = column

		local keyTitle = makeLabel(keyBlock, "Access key", 12, Enum.Font.BuilderSansMedium, "dim")
		keyTitle.Size = UDim2.new(1, 0, 0, 14)

		local keyFrame, keyBox, keyStroke = makeInput(keyBlock, "Key from the other computer", "", 36)
		keyFrame.Position = UDim2.fromOffset(0, 20)
		keyBox.Size = UDim2.new(1, -20, 1, 0)

		local keyHint = makeLabel(keyBlock, "Needed only for another computer.", 12, nil, "dim")
		keyHint.Position = UDim2.fromOffset(0, 62)
		keyHint.Size = UDim2.new(1, 0, 0, 16)

		-- Toggles
		local divider = makeDivider(column)
		divider.LayoutOrder = 3

		local function switchRow(order, titleText, subtitle, initial)
			local row = Instance.new("Frame")
			row.BackgroundTransparency = 1
			row.Size = UDim2.new(1, 0, 0, 52)
			row.LayoutOrder = order
			row.Parent = column

			local rowTitle = makeLabel(row, titleText, 14, Enum.Font.BuilderSansMedium, "text")
			rowTitle.Position = UDim2.fromOffset(0, 6)
			rowTitle.Size = UDim2.new(1, -56, 0, 20)

			local rowSub = makeLabel(row, subtitle, 12, nil, "dim")
			rowSub.Position = UDim2.fromOffset(0, 26)
			rowSub.Size = UDim2.new(1, -56, 0, 16)
			rowSub.TextTruncate = Enum.TextTruncate.AtEnd

			local switch = makeSwitch(row, initial)
			switch.track.AnchorPoint = Vector2.new(1, 0.5)
			switch.track.Position = UDim2.new(1, 0, 0.5, 0)
			return switch
		end

		ui.notifySwitch = switchRow(4, "Connect prompt", "Ask when Tether is found", notifyEnabled)
		ui.autoSwitch = switchRow(5, "Reconnect on launch", "Start syncing when Studio opens", autoConnect)

		-- Project (read only; it comes from the Tether server)
		local projectBlock = Instance.new("Frame")
		projectBlock.BackgroundTransparency = 1
		projectBlock.Size = UDim2.new(1, 0, 0, 0)
		projectBlock.AutomaticSize = Enum.AutomaticSize.Y
		projectBlock.LayoutOrder = 6
		projectBlock.Visible = false
		projectBlock.Parent = column
		listLayout(projectBlock, Enum.FillDirection.Vertical, 8)

		local card = makeCard(projectBlock)
		card.Size = UDim2.new(1, 0, 0, 0)
		card.AutomaticSize = Enum.AutomaticSize.Y
		card.LayoutOrder = 1
		padding(card, 12, 12, 12, 12)
		listLayout(card, Enum.FillDirection.Vertical, 2)

		local projectCaption = makeLabel(card, "Project", 12, nil, "dim")
		projectCaption.Size = UDim2.new(1, 0, 0, 16)
		projectCaption.LayoutOrder = 1

		local projectName = makeLabel(card, "", 14, Enum.Font.BuilderSansBold, "text")
		projectName.Size = UDim2.new(1, 0, 0, 20)
		projectName.TextTruncate = Enum.TextTruncate.AtEnd
		projectName.LayoutOrder = 2

		local projectFolder = makeLabel(card, "", 12, nil, "sub")
		projectFolder.Size = UDim2.new(1, 0, 0, 16)
		projectFolder.TextTruncate = Enum.TextTruncate.AtEnd
		projectFolder.LayoutOrder = 3

		local placeLabel = makeLabel(card, "", 12, nil, "dim")
		placeLabel.Size = UDim2.new(1, 0, 0, 16)
		placeLabel.TextTruncate = Enum.TextTruncate.AtEnd
		placeLabel.LayoutOrder = 4

		local projectNote = makeLabel(projectBlock, "Change the project from the terminal.", 12, nil, "dim")
		projectNote.Size = UDim2.new(1, 0, 0, 0)
		projectNote.AutomaticSize = Enum.AutomaticSize.Y
		projectNote.TextWrapped = true
		projectNote.TextYAlignment = Enum.TextYAlignment.Top
		projectNote.LayoutOrder = 2

		-- Update notice (shown when the server finds a newer release)
		local updateBlock = Instance.new("Frame")
		updateBlock.BackgroundTransparency = 1
		updateBlock.Size = UDim2.new(1, 0, 0, 0)
		updateBlock.AutomaticSize = Enum.AutomaticSize.Y
		updateBlock.LayoutOrder = 7
		updateBlock.Visible = false
		updateBlock.Parent = column

		local updateLabel = makeLabel(updateBlock, "", 12, nil, "amber")
		updateLabel.Size = UDim2.new(1, 0, 0, 0)
		updateLabel.AutomaticSize = Enum.AutomaticSize.Y
		updateLabel.TextWrapped = true

		-- A report is much easier with the facts in one place.
		local toolsBlock = Instance.new("Frame")
		toolsBlock.BackgroundTransparency = 1
		toolsBlock.Size = UDim2.new(1, 0, 0, 0)
		toolsBlock.AutomaticSize = Enum.AutomaticSize.Y
		toolsBlock.LayoutOrder = 8
		toolsBlock.Parent = column
		listLayout(toolsBlock, Enum.FillDirection.Vertical, 6)

		local toolsNote = makeLabel(
			toolsBlock,
			"If something goes wrong, copy this into your bug report.",
			12,
			nil,
			"dim"
		)
		toolsNote.Size = UDim2.new(1, 0, 0, 0)
		toolsNote.AutomaticSize = Enum.AutomaticSize.Y
		toolsNote.TextWrapped = true
		toolsNote.TextYAlignment = Enum.TextYAlignment.Top

		local backupButton = makeButton(toolsBlock, "Back up now", "secondary", 13)
		backupButton.Size = UDim2.new(1, 0, 0, 32)

		local diagnosticsButton = makeButton(toolsBlock, "Copy diagnostics", "secondary", 13)
		diagnosticsButton.Size = UDim2.new(1, 0, 0, 32)

		ui.addressBox = addressBox
		ui.addressStroke = addressStroke
		ui.resetButton = resetButton
		ui.keyBlock = keyBlock
		ui.keyBox = keyBox
		ui.keyStroke = keyStroke
		ui.projectBlock = projectBlock
		ui.projectName = projectName
		ui.projectFolder = projectFolder
		ui.placeLabel = placeLabel
		ui.updateBlock = updateBlock
		ui.updateLabel = updateLabel
		ui.backupButton = backupButton
		ui.diagnosticsButton = diagnosticsButton
	end

	-- Toast: bottom-right prompt shown when a server is found
	do
		local toast = Instance.new("CanvasGroup")
		toast.Name = "Toast"
		toast.AnchorPoint = Vector2.new(1, 1)
		toast.Position = UDim2.new(1, -PAD, 1, -(TAB_BAR + PAD))
		toast.Size = UDim2.new(1, -PAD * 2, 0, 0)
		toast.AutomaticSize = Enum.AutomaticSize.Y
		toast.BorderSizePixel = 0
		toast.GroupTransparency = 1
		toast.Visible = false
		toast.ZIndex = 10
		toast.Parent = root
		corner(toast, 12)
		stroke(toast)
		addTheme(toast, "BackgroundColor3", "card")
		padding(toast, 14, 14, 14, 14)
		listLayout(toast, Enum.FillDirection.Vertical, 10)
		local toastLimit = Instance.new("UISizeConstraint")
		toastLimit.MaxSize = Vector2.new(300, math.huge)
		toastLimit.Parent = toast

		local titleRow = Instance.new("Frame")
		titleRow.BackgroundTransparency = 1
		titleRow.Size = UDim2.new(1, 0, 0, 20)
		titleRow.LayoutOrder = 1
		titleRow.Parent = toast
		local titleRowLayout = listLayout(titleRow, Enum.FillDirection.Horizontal, 8)
		titleRowLayout.VerticalAlignment = Enum.VerticalAlignment.Center

		local dot = Instance.new("Frame")
		dot.Size = UDim2.fromOffset(8, 8)
		dot.BorderSizePixel = 0
		dot.LayoutOrder = 1
		dot.Parent = titleRow
		corner(dot, 4)
		addTheme(dot, "BackgroundColor3", "green")

		local toastTitle = makeLabel(titleRow, "Tether found", 14, Enum.Font.BuilderSansBold, "text")
		toastTitle.AutomaticSize = Enum.AutomaticSize.XY
		toastTitle.LayoutOrder = 2

		local message = makeLabel(toast, "", 13, nil, "sub")
		message.Size = UDim2.new(1, 0, 0, 0)
		message.AutomaticSize = Enum.AutomaticSize.Y
		message.TextWrapped = true
		message.TextYAlignment = Enum.TextYAlignment.Top
		message.LayoutOrder = 2

		local buttonRow = Instance.new("Frame")
		buttonRow.BackgroundTransparency = 1
		buttonRow.Size = UDim2.new(1, 0, 0, 36)
		buttonRow.LayoutOrder = 3
		buttonRow.Parent = toast
		listLayout(buttonRow, Enum.FillDirection.Horizontal, 8)

		local acceptButton = makeButton(buttonRow, "Connect", "primary", 14)
		acceptButton.Size = UDim2.new(0.5, -4, 1, 0)
		acceptButton.LayoutOrder = 1

		local dismissButton = makeButton(buttonRow, "Not now", "secondary", 14)
		dismissButton.Size = UDim2.new(0.5, -4, 1, 0)
		dismissButton.LayoutOrder = 2

		ui.toast = toast
		ui.toastMessage = message
		ui.toastAccept = acceptButton
		ui.toastDismiss = dismissButton
	end

	-- Resizing: the ring uses whatever room is left, and small windows drop
	-- the less important pieces instead of clipping.
	local function relayout()
		local size = pagesHolder.AbsoluteSize
		local width = math.max(0, size.X - PAD * 2)
		local height = size.Y

		ui.version.Visible = size.X >= 300

		local showDetail = height >= 230
		ui.detailLabel.Visible = showDetail
		local showStats = height >= 250
		ui.showStats = showStats
		ui.statsLabel.Visible = showStats and ui.statsLabel.Text ~= ""
		ui.statusLabel.TextSize = width >= 240 and 24 or 20

		local detailHeight = 0
		if showDetail then
			detailHeight = width < 240 and 54 or 40
		end
		local statsHeight = showStats and 18 or 0
		local reserved = 32 + 6 + 68 + 6 + detailHeight + 12 + statsHeight
		local holder = math.min(width * 0.8, height - reserved, 230)
		local ring = holder / 1.36

		if ring < 48 then
			ui.ringHolder.Visible = false
		else
			ui.ringHolder.Visible = true
			local function square(item, value)
				local rounded = math.floor(value)
				item.Size = UDim2.fromOffset(rounded, rounded)
			end
			square(ui.ringHolder, ring * 1.36)
			square(ui.glowOuter, ring * 1.34)
			square(ui.glowInner, ring * 1.16)
			square(ui.ring, ring)
			square(ui.iconHolder, ring * 0.42)
		end
	end
	ui.relayout = relayout
	relayout()
	connectGui(pagesHolder:GetPropertyChangedSignal("AbsoluteSize"), relayout)
end

buildUi()

local function showKeyMasked()
	ui.keyBox.Text = accessKey ~= "" and MASK or ""
end

showKeyMasked()

-- Status icon, activity feed, and status ------------------------------------

local GLYPHS = {
	check = { "checkShort", "checkLong" },
	dots = { "dot1", "dot2", "dot3" },
	pause = { "barA", "barB" },
	dot = { "dotBig" },
	bang = { "bang" },
}

local function setGlyph(kind, color)
	for _, piece in pairs(ui.glyphParts) do
		piece.Visible = false
	end
	for _, name in ipairs(GLYPHS[kind]) do
		local piece = ui.glyphParts[name]
		piece.Visible = true
		if piece:IsA("TextLabel") then
			piece.TextColor3 = color
		else
			piece.BackgroundColor3 = color
		end
	end
end

local function formatAgo(stamp)
	if not stamp or stamp == 0 then
		return "never"
	end
	local seconds = os.time() - stamp
	if seconds < 2 then
		return "now"
	end
	if seconds < 60 then
		return seconds .. "s"
	end
	if seconds < 3600 then
		return math.floor(seconds / 60) .. "m"
	end
	return math.floor(seconds / 3600) .. "h"
end

local function kindColor(kind)
	if kind == "sent" then
		return palette.accent
	end
	if kind == "received" or kind == "success" then
		return palette.green
	end
	if kind == "error" then
		return palette.red
	end
	return palette.dim
end

local function renderRow(entry)
	entry.dot.BackgroundColor3 = kindColor(entry.kind)
	entry.title.TextColor3 = entry.kind == "error" and palette.red or palette.text
	if entry.detailLabel then
		entry.detailLabel.TextColor3 = palette.sub
	end
	entry.time.TextColor3 = palette.dim
	entry.divider.BackgroundColor3 = palette.border
end

local function addLog(kind, label, detail, path)
	logId += 1

	local row = Instance.new("Frame")
	row.Name = "Row"
	row.BackgroundTransparency = 1
	row.Size = UDim2.new(1, 0, 0, 0)
	row.AutomaticSize = Enum.AutomaticSize.Y
	row.LayoutOrder = -logId
	padding(row, 9, 0, 0, 0)
	listLayout(row, Enum.FillDirection.Vertical, 2)

	local top = Instance.new("Frame")
	top.BackgroundTransparency = 1
	top.Size = UDim2.new(1, 0, 0, 18)
	top.LayoutOrder = 1
	top.Parent = row

	local dot = Instance.new("Frame")
	dot.AnchorPoint = Vector2.new(0, 0.5)
	dot.Position = UDim2.new(0, 2, 0.5, 0)
	dot.Size = UDim2.fromOffset(6, 6)
	dot.BorderSizePixel = 0
	dot.Parent = top
	corner(dot, 3)

	-- A button so a row with a path can be clicked; it looks like a label.
	local title = Instance.new("TextButton")
	title.AutoButtonColor = false
	title.BackgroundTransparency = 1
	title.BorderSizePixel = 0
	title.Position = UDim2.fromOffset(16, 0)
	title.Size = UDim2.new(1, -72, 1, 0)
	title.Font = Enum.Font.BuilderSansBold
	title.TextSize = 13
	title.Text = label
	title.TextXAlignment = Enum.TextXAlignment.Left
	title.TextTruncate = Enum.TextTruncate.AtEnd
	title.Parent = top

	local time = Instance.new("TextLabel")
	time.BackgroundTransparency = 1
	time.AnchorPoint = Vector2.new(1, 0)
	time.Position = UDim2.new(1, 0, 0, 0)
	time.Size = UDim2.new(0, 48, 1, 0)
	time.Font = Enum.Font.BuilderSans
	time.TextSize = 12
	time.TextXAlignment = Enum.TextXAlignment.Right
	time.Parent = top

	local detailLabel = nil
	if detail and detail ~= "" then
		local holder = Instance.new("Frame")
		holder.BackgroundTransparency = 1
		holder.Size = UDim2.new(1, 0, 0, 16)
		holder.LayoutOrder = 2
		holder.Parent = row

		detailLabel = Instance.new("TextLabel")
		detailLabel.BackgroundTransparency = 1
		detailLabel.Position = UDim2.fromOffset(16, 0)
		detailLabel.Size = UDim2.new(1, -16, 1, 0)
		detailLabel.Font = Enum.Font.BuilderSans
		detailLabel.TextSize = 12
		detailLabel.Text = detail
		detailLabel.TextXAlignment = Enum.TextXAlignment.Left
		detailLabel.TextTruncate = Enum.TextTruncate.AtEnd
		detailLabel.Parent = holder
	end

	local spacer = Instance.new("Frame")
	spacer.BackgroundTransparency = 1
	spacer.Size = UDim2.new(1, 0, 0, 7)
	spacer.LayoutOrder = 3
	spacer.Parent = row

	local divider = Instance.new("Frame")
	divider.BorderSizePixel = 0
	divider.Size = UDim2.new(1, 0, 0, 1)
	divider.LayoutOrder = 4
	divider.Parent = row

	local entry = {
		row = row,
		dot = dot,
		title = title,
		detailLabel = detailLabel,
		time = time,
		divider = divider,
		kind = kind,
		label = label,
		detail = detail,
		path = path,
		stamp = os.time(),
	}
	table.insert(logRows, entry)
	renderRow(entry)
	time.Text = formatAgo(entry.stamp)
	row.Parent = ui.logScroll

	if type(path) == "string" and path ~= "" then
		-- Click opens the script; right-click copies its path instead.
		connectGui(title.MouseButton1Click, function()
			openScriptAt(path)
		end)
		connectGui(title.MouseButton2Click, function()
			copyText(path, "Path")
		end)
		connectGui(title.MouseEnter, function()
			title.TextColor3 = palette.accent
		end)
		connectGui(title.MouseLeave, function()
			renderRow(entry)
		end)
	end

	if #logRows > 100 then
		local oldest = table.remove(logRows, 1)
		oldest.row:Destroy()
	end
	ui.emptyLabel.Visible = false
	ui.logScroll.CanvasPosition = Vector2.zero
end

local function clearLog()
	for _, entry in ipairs(logRows) do
		entry.row:Destroy()
	end
	logRows = {}
	logId = 0
	ui.emptyLabel.Visible = true
	ui.logScroll.CanvasPosition = Vector2.zero
end

-- Small shared helpers -------------------------------------------------------

-- A clock time for "last sync 12:03".
local function formatClock(stamp)
	if not stamp or stamp == 0 then
		return ""
	end
	return os.date("%H:%M", stamp)
end

-- Which place is open: its id, or its name while it has never been saved.
-- Empty when Studio will not say, which must never stop a sync by itself.
local function placeIdentity()
	local okId, id = pcall(function()
		return game.PlaceId
	end)
	if okId and type(id) == "number" and id > 0 then
		return "id:" .. tostring(math.floor(id))
	end
	local okName, name = pcall(function()
		return game.Name
	end)
	if okName and type(name) == "string" and trim(name) ~= "" then
		return "name:" .. trim(name)
	end
	return ""
end

-- True (and syncing stopped) when the open place is no longer the one this
-- session started in.  Opening a different place must not write its scripts
-- into this session's folder, or this folder's scripts into it.
local function placeChanged()
	if not syncing then
		return false
	end
	local current = placeIdentity()
	if syncStats.place == "" then
		-- The place could not be named when syncing started; name it now
		-- rather than stopping a sync that may be perfectly fine.
		syncStats.place = current
		return false
	end
	if current == "" or current == syncStats.place then
		return false
	end
	stopSync()
	plugin:SetSetting("TetherSyncing", false)
	addLog("error", "Place changed", "Syncing stopped; reconnect in the right place")
	showToast("Place changed. Tether stopped syncing.")
	return true
end

-- How many Studio changes the server has not confirmed yet.
local function unsentCount()
	local total = 0
	for _ in pairs(unsent) do
		total += 1
	end
	return total
end

-- Puts text on the clipboard.  Studio is the only place offering
-- setclipboard, and it can refuse, so never let a failure break the window.
function copyText(text, what)
	if type(text) ~= "string" or text == "" then
		return false
	end
	local ok = pcall(function()
		setclipboard(text)
	end)
	if ok then
		showToast((what or "Text") .. " copied to the clipboard.")
	else
		addLog("error", "Couldn't copy")
	end
	return ok
end

-- Opens the remembered script for a path.  If it is gone, the path is still
-- useful, so copy it instead of doing nothing.
function openScriptAt(path)
	if type(path) ~= "string" or path == "" then
		return false
	end
	local script = findScriptByPath(path)
	if not script then
		copyText(path, "Path")
		return false
	end
	local ok = pcall(function()
		plugin:OpenScript(script)
	end)
	if not ok then
		copyText(path, "Path")
		return false
	end
	return true
end

local function rgb(color)
	local function channel(value)
		local number = math.floor(math.max(0, math.min(1, value)) * 255 + 0.5)
		return string.format("%02X", number)
	end
	return "#" .. channel(color.R) .. channel(color.G) .. channel(color.B)
end

-- The line under the status words: what Tether is doing right now.
local function updateStats()
	local label = ui.statsLabel
	if not label then
		return
	end
	local text = ""
	local waiting = unsentCount()
	if syncStats.placePrompt then
		text = "Different place"
	elseif syncing and serverDown and waiting > 0 then
		text = waiting == 1 and "1 change waiting to send" or (waiting .. " changes waiting to send")
	elseif syncing and not serverDown and not initialized and syncStats.total > 0 then
		text = string.format("Comparing %d of %d scripts", syncStats.done, syncStats.total)
	elseif syncing and not serverDown then
		local parts = {}
		if syncStats.scripts > 0 then
			parts[#parts + 1] = syncStats.scripts == 1 and "1 script" or (syncStats.scripts .. " scripts")
		end
		if syncStats.last > 0 then
			parts[#parts + 1] = "last sync " .. formatClock(syncStats.last)
		end
		text = table.concat(parts, " · ")
	end
	label.Text = text
	label.Visible = ui.showStats == true and text ~= ""
end

-- Review page ---------------------------------------------------------------
-- Conflicts and large deletions wait here until the user picks a side.

local function reviewCount()
	return #reviewItems + (bulkDelete and 1 or 0) + (syncStats.placePrompt and 1 or 0)
end

function renderReview()
	local scroll = ui.reviewScroll
	if not scroll then
		return
	end
	for _, child in ipairs(scroll:GetChildren()) do
		if child:IsA("GuiObject") then
			child:Destroy()
		end
	end

	ui.reviewEmpty.Visible = reviewCount() == 0
	ui.reviewEmpty.Text = "Nothing needs your attention."

	local order = 1

	if type(syncStats.placePrompt) == "table" then
		-- This folder was last synced with a different place.  Nothing has
		-- been written or deleted; the user chooses before anything moves.
		local function placeText(place)
			if type(place) == "table" then
				if type(place.name) == "string" and place.name ~= "" then
					return place.name
				end
				if place.id ~= nil then
					return tostring(place.id)
				end
			end
			return "another place"
		end

		local card = makeCard(scroll)
		card.Size = UDim2.new(1, 0, 0, 0)
		card.AutomaticSize = Enum.AutomaticSize.Y
		card.LayoutOrder = order
		order += 1
		padding(card, 12, 12, 12, 12)
		listLayout(card, Enum.FillDirection.Vertical, 6)

		local title = makeLabel(card, "Different place open?", 14, Enum.Font.BuilderSansBold, "text")
		title.Size = UDim2.new(1, 0, 0, 20)
		title.LayoutOrder = 1

		local body = makeLabel(
			card,
			"This folder was last synced with "
				.. placeText(syncStats.placePrompt.stored)
				.. ". "
				.. placeText(syncStats.placePrompt.current)
				.. " is open now. Nothing has been changed.",
			12,
			nil,
			"sub"
		)
		body.Size = UDim2.new(1, 0, 0, 0)
		body.AutomaticSize = Enum.AutomaticSize.Y
		body.TextWrapped = true
		body.TextYAlignment = Enum.TextYAlignment.Top
		body.LayoutOrder = 2

		local row = Instance.new("Frame")
		row.BackgroundTransparency = 1
		row.Size = UDim2.new(1, 0, 0, 32)
		row.LayoutOrder = 3
		row.Parent = card
		listLayout(row, Enum.FillDirection.Horizontal, 8)

		local use = makeButton(row, "Use this place", "primary", 13)
		use.Size = UDim2.new(0.5, -4, 1, 0)
		use.LayoutOrder = 1
		use.MouseButton1Click:Connect(function()
			syncStats.placePrompt = nil
			syncStats.confirmPlace = true
			plugin:SetSetting("TetherSyncing", true)
			startSync()
		end)

		local cancel = makeButton(row, "Cancel", "secondary", 13)
		cancel.Size = UDim2.new(0.5, -4, 1, 0)
		cancel.LayoutOrder = 2
		cancel.MouseButton1Click:Connect(function()
			syncStats.placePrompt = nil
			plugin:SetSetting("TetherSyncing", false)
			renderReview()
			updateGui()
		end)
	end

	if bulkDelete then
		local card = makeCard(scroll)
		card.Size = UDim2.new(1, 0, 0, 0)
		card.AutomaticSize = Enum.AutomaticSize.Y
		card.LayoutOrder = order
		order += 1
		padding(card, 12, 12, 12, 12)
		listLayout(card, Enum.FillDirection.Vertical, 6)

		local title = makeLabel(card, "Delete a lot of files?", 14, Enum.Font.BuilderSansBold, "text")
		title.Size = UDim2.new(1, 0, 0, 20)
		title.LayoutOrder = 1

		local diskCount = type(bulkDelete.disk) == "table" and #bulkDelete.disk or 0
		local studioCount = type(bulkDelete.studio) == "table" and #bulkDelete.studio or 0
		local body = makeLabel(
			card,
			string.format(
				"This would delete %d file(s) on disk and %d script(s) in Studio.",
				diskCount,
				studioCount
			),
			12,
			nil,
			"sub"
		)
		body.Size = UDim2.new(1, 0, 0, 0)
		body.AutomaticSize = Enum.AutomaticSize.Y
		body.TextWrapped = true
		body.TextYAlignment = Enum.TextYAlignment.Top
		body.LayoutOrder = 2
		if type(bulkDelete.backedUp) == "string" and bulkDelete.backedUp ~= "" then
			body.Text = body.Text .. "\nBacked up first: " .. bulkDelete.backedUp .. "."
		end

		-- A backup of the disk files is one click away; deleting stays a
		-- separate, deliberate click afterwards.
		local backedUp = type(bulkDelete.backedUp) == "string" and bulkDelete.backedUp ~= ""
		local backupButton = makeButton(
			card,
			backedUp and "Backed up" or "Back up first",
			"ghost",
			12
		)
		backupButton.Size = UDim2.new(1, 0, 0, 28)
		backupButton.LayoutOrder = 3
		backupButton.MouseButton1Click:Connect(function()
			backupNow(function(result)
				if result and bulkDelete then
					bulkDelete.backedUp = result.file or ""
					renderReview()
				end
			end, backupButton)
		end)

		local row = Instance.new("Frame")
		row.BackgroundTransparency = 1
		row.Size = UDim2.new(1, 0, 0, 32)
		row.LayoutOrder = 4
		row.Parent = card
		listLayout(row, Enum.FillDirection.Horizontal, 8)

		local keep = makeButton(row, "Keep both", "secondary", 13)
		keep.Size = UDim2.new(0.5, -4, 1, 0)
		keep.LayoutOrder = 1
		keep.MouseButton1Click:Connect(function()
			decideBulkDelete(false)
		end)

		local remove = makeButton(row, "Delete", "primary", 13)
		remove.Size = UDim2.new(0.5, -4, 1, 0)
		remove.LayoutOrder = 2
		remove.MouseButton1Click:Connect(function()
			decideBulkDelete(true)
		end)
	end

	for _, item in ipairs(reviewItems) do
		local card = makeCard(scroll)
		card.Size = UDim2.new(1, 0, 0, 0)
		card.AutomaticSize = Enum.AutomaticSize.Y
		card.LayoutOrder = order
		order += 1
		padding(card, 12, 12, 12, 12)
		listLayout(card, Enum.FillDirection.Vertical, 6)

		local name = item.diskPath or item.studioPath or item.path or "A script"
		local title = makeLabel(card, name, 13, Enum.Font.BuilderSansBold, "text")
		title.Size = UDim2.new(1, 0, 0, 20)
		title.TextTruncate = Enum.TextTruncate.AtEnd
		title.LayoutOrder = 1
		if type(item.path) == "string" then
			-- Right-click copies the path, for pasting into an editor.
			connectGui(title.MouseButton2Click, function()
				copyText(name, "Path")
			end)
		end

		-- Say which side is a deletion, so "Keep disk" on a deleted file is
		-- not mistaken for keeping a script.
		local diskGone = type(item.diskContent) ~= "string"
		local studioGone = type(item.studioContent) ~= "string"
		local noteText = "Both sides changed since the last sync."
		local studioText = "Keep Studio"
		local diskText = "Keep disk"
		if diskGone and not studioGone then
			noteText = "The file was deleted on disk, but the script changed in Studio."
			diskText = "Delete Studio"
		elseif studioGone and not diskGone then
			noteText = "The script was deleted in Studio, but the file changed on disk."
			studioText = "Delete disk"
		end

		local note = makeLabel(card, noteText, 12, nil, "dim")
		note.Size = UDim2.new(1, 0, 0, 0)
		note.AutomaticSize = Enum.AutomaticSize.Y
		note.TextWrapped = true
		note.TextYAlignment = Enum.TextYAlignment.Top
		note.LayoutOrder = 2

		-- A diff needs both sides; a deletion has nothing to compare.
		local bothSides = type(item.path) == "string" and not diskGone and not studioGone
		local expanded = bothSides and reviewPanels[item.path] == true
		if bothSides then
			local tools = Instance.new("Frame")
			tools.BackgroundTransparency = 1
			tools.Size = UDim2.new(1, 0, 0, 28)
			tools.LayoutOrder = 3
			tools.Parent = card
			listLayout(tools, Enum.FillDirection.Horizontal, 8)

			local toggle = makeButton(tools, expanded and "Hide changes" or "Show changes", "ghost", 12)
			toggle.Size = UDim2.new(0.5, -4, 1, 0)
			toggle.LayoutOrder = 1
			toggle.MouseButton1Click:Connect(function()
				reviewPanels[item.path] = (not reviewPanels[item.path]) or nil
				renderReview()
			end)

			local openButton = makeButton(tools, "Open in Studio", "ghost", 12)
			openButton.Size = UDim2.new(0.5, -4, 1, 0)
			openButton.LayoutOrder = 2
			openButton.MouseButton1Click:Connect(function()
				openScriptAt(item.path)
			end)
		end

		if expanded then
			local panel = Instance.new("Frame")
			panel.BorderSizePixel = 0
			panel.Size = UDim2.new(1, 0, 0, 0)
			panel.AutomaticSize = Enum.AutomaticSize.Y
			panel.LayoutOrder = 4
			panel.Parent = card
			corner(panel, 8)
			addTheme(panel, "BackgroundColor3", "bg")
			padding(panel, 8, 8, 8, 8)

			local result = diff.build(item.diskContent, item.studioContent)
			local dim = rgb(palette.dim)
			local lines = { '<font color="' .. dim .. '">- disk    + Studio</font>' }
			if #result.rows == 0 then
				lines[#lines + 1] = '<font color="' .. dim .. '">The copies are the same.</font>'
			end
			for _, row in ipairs(result.rows) do
				if row.kind == "disk" then
					lines[#lines + 1] = '<font color="'
						.. rgb(palette.red)
						.. '">- '
						.. diff.escape(diff.clip(row.text))
						.. "</font>"
				elseif row.kind == "studio" then
					lines[#lines + 1] = '<font color="'
						.. rgb(palette.green)
						.. '">+ '
						.. diff.escape(diff.clip(row.text))
						.. "</font>"
				elseif row.kind == "skip" then
					lines[#lines + 1] = '<font color="'
						.. dim
						.. '">  ... '
						.. row.count
						.. " more lines</font>"
				else
					lines[#lines + 1] = '<font color="'
						.. rgb(palette.sub)
						.. '">  '
						.. diff.escape(diff.clip(row.text))
						.. "</font>"
				end
			end

			local code = Instance.new("TextLabel")
			code.BackgroundTransparency = 1
			code.Size = UDim2.new(1, 0, 0, 0)
			code.AutomaticSize = Enum.AutomaticSize.Y
			code.Font = Enum.Font.Code
			code.TextSize = 12
			code.TextXAlignment = Enum.TextXAlignment.Left
			code.TextYAlignment = Enum.TextYAlignment.Top
			code.TextWrapped = false
			code.RichText = true
			code.Text = table.concat(lines, "\n")
			code.Parent = panel
		end

		local row = Instance.new("Frame")
		row.BackgroundTransparency = 1
		row.Size = UDim2.new(1, 0, 0, 32)
		row.LayoutOrder = 5
		row.Parent = card
		listLayout(row, Enum.FillDirection.Horizontal, 8)

		local studioButton = makeButton(row, studioText, "secondary", 13)
		studioButton.Size = UDim2.new(0.5, -4, 1, 0)
		studioButton.LayoutOrder = 1
		studioButton.MouseButton1Click:Connect(function()
			resolveConflict(item.path, "studio")
		end)

		local diskButton = makeButton(row, diskText, "secondary", 13)
		diskButton.Size = UDim2.new(0.5, -4, 1, 0)
		diskButton.LayoutOrder = 2
		diskButton.MouseButton1Click:Connect(function()
			resolveConflict(item.path, "disk")
		end)
	end
end

local function updateGui()
	if not widget.Enabled then
		return
	end

	local label, color, glyph, hint
	if problem == "refused" then
		label, color, glyph = "Can't connect", palette.red, "bang"
		if isRemoteAddress(address) then
			hint = "Enter this server's access key in Settings."
		else
			hint = "Tether didn't accept this plugin."
		end
	elseif problem == "blocked" then
		label, color, glyph = "Can't connect", palette.red, "bang"
		hint = "Studio blocked the request. Allow it when asked."
	elseif syncStats.busy then
		label, color, glyph = "Another window", palette.amber, "dots"
		hint = "Only one Studio can sync this folder."
	elseif syncing and serverDown then
		label, color, glyph = "Connecting", palette.amber, "dots"
		hint = "Waiting for Tether to start."
	elseif syncing then
		label, color, glyph = "Connected", palette.green, "check"
		hint = "Syncing with " .. displayAddress(address)
	elseif serverFound then
		label, color, glyph = "Ready", palette.accent, "dot"
		hint = "Tether is running."
	else
		label, color, glyph = "Not connected", palette.dim, "pause"
		hint = "Waiting for Tether to start."
	end

	ui.statusLabel.Text = label
	ui.detailLabel.Text = hint
	ui.detailLabel.TextColor3 = problem and palette.red or palette.sub
	ui.ringStroke.Color = color
	ui.glowInner.BackgroundColor3 = color
	ui.glowOuter.BackgroundColor3 = color
	setGlyph(glyph, color)

	ui.connectButton.Text = syncing and "Disconnect" or "Connect"
	setButtonState(ui.connectState, syncing and "secondary" or "primary", false)
	ui.takeoverButton.Visible = syncStats.busy == true
	setButtonState(ui.syncAllState, "ghost", not (syncing and initialized and not serverDown))

	local hasProject = serverInfo.project ~= ""
	ui.projectPill.Text = serverInfo.project
	ui.projectPill.Visible = hasProject
	ui.projectBlock.Visible = hasProject
	ui.projectName.Text = serverInfo.project
	ui.projectFolder.Text = serverInfo.folder
	ui.placeLabel.Text = serverInfo.place ~= ""
		and ("Last synced with: " .. serverInfo.place)
		or "Not synced yet"

	local latest = serverInfo.latest
	local updateVisible = latest ~= "" and latest ~= TETHER_VERSION
	ui.updateBlock.Visible = updateVisible
	if updateVisible then
		ui.updateLabel.Text = "Update available: v" .. latest .. " (run: tether update)"
	end

	ui.resetButton.Visible = address ~= DEFAULT_ADDRESS
	ui.keyBlock.Visible = isRemoteAddress(address)

	-- The Review tab shows how many decisions are waiting.
	local reviewTab = tabButtons.review
	if reviewTab then
		local waiting = reviewCount()
		reviewTab.button.Text = waiting > 0 and ("Review (" .. waiting .. ")") or "Review"
		if activeTab ~= "review" then
			reviewTab.button.TextColor3 = waiting > 0 and palette.amber or palette.dim
		end
	end

	updateStats()
end

function selectTab(name)
	activeTab = name
	for key, page in pairs(ui.pages) do
		page.Visible = key == name
	end
	for key, tab in pairs(tabButtons) do
		local active = key == name
		tab.button.TextColor3 = active and palette.text or palette.dim
		tab.button.Font = active and Enum.Font.BuilderSansBold or Enum.Font.BuilderSansMedium
		tab.line.Visible = active
	end
end

local function applyTheme()
	computePalette()
	for _, item in ipairs(themed) do
		item.instance[item.property] = palette[item.key]
	end
	for _, state in ipairs(buttons) do
		refreshButton(state, false)
	end
	for _, item in ipairs(switches) do
		refreshSwitch(item, false)
	end
	for _, entry in ipairs(logRows) do
		renderRow(entry)
	end
	selectTab(activeTab)
	renderReview()
	updateGui()
end

-- Toast ---------------------------------------------------------------------

local toastShown = false

function showToast(message)
	local toast = ui.toast
	ui.toastMessage.Text = message
	toast.Visible = true
	toast.Position = UDim2.new(1, -PAD, 1, -(TAB_BAR + PAD) + 16)
	toast.GroupTransparency = 1
	toastShown = true
	TweenService:Create(
		toast,
		TweenInfo.new(0.25, Enum.EasingStyle.Quad, Enum.EasingDirection.Out),
		{ Position = UDim2.new(1, -PAD, 1, -(TAB_BAR + PAD)), GroupTransparency = 0 }
	):Play()
end

local function hideToast()
	if not toastShown then
		return
	end
	toastShown = false
	local toast = ui.toast
	local tween = TweenService:Create(
		toast,
		TweenInfo.new(0.2, Enum.EasingStyle.Quad, Enum.EasingDirection.In),
		{ Position = UDim2.new(1, -PAD, 1, -(TAB_BAR + PAD) + 16), GroupTransparency = 1 }
	)
	tween.Completed:Connect(function()
		if not toastShown then
			toast.Visible = false
		end
	end)
	tween:Play()
end

local function promptConnect()
	if syncing or not notifyEnabled then
		return
	end
	if not widget.Enabled then
		widget.Enabled = true
	end
	showToast("Tether is running at " .. displayAddress(address) .. ". Connect and start syncing?")
end

-- Talking to the server -----------------------------------------------------

-- True when Studio (or something in between) says we are sending too many requests.
local function isThrottled(err, status)
	if status == 429 then
		return true
	end
	local lower = string.lower(tostring(err or ""))
	return string.find(lower, "exceeded", 1, true) ~= nil
		or string.find(lower, "too many requests", 1, true) ~= nil
end

local function rawRequest(method, path, body)
	local ok, response = pcall(function()
		local headers = {
			["X-Tether-Token"] = currentToken(),
			["X-Tether-Session"] = sessionId,
		}
		if syncStats.takeover then
			-- One-shot: asking to take over from the other window.
			headers["X-Tether-Takeover"] = "1"
			syncStats.takeover = false
		end
		local options = {
			Url = baseUrl .. path,
			Method = method,
			Headers = headers,
		}
		if body ~= nil then
			headers["Content-Type"] = "application/json"
			options.Body = HttpService:JSONEncode(body)
		end
		return HttpService:RequestAsync(options)
	end)

	if not ok then
		return nil, tostring(response), nil
	end

	local status = tonumber(response.StatusCode) or 0
	if not response.Success or status < 200 or status >= 300 then
		local message = string.format(
			"HTTP %s: %s",
			tostring(response.StatusCode),
			tostring(response.StatusMessage or "")
		)
		-- The server's own explanation (when it sent one) is worth more
		-- than the bare status line, for logs and for the user.
		local bodyOk, decoded = pcall(function()
			return HttpService:JSONDecode(response.Body)
		end)
		local errorCode = nil
		if bodyOk and type(decoded) == "table" then
			if type(decoded.error) == "string" then
				message = string.format("HTTP %s: %s", tostring(response.StatusCode), decoded.error)
			end
			if type(decoded.code) == "string" then
				errorCode = decoded.code
			end
		end
		return nil, message, status, errorCode
	end

	local decodedOk, decoded = pcall(function()
		return HttpService:JSONDecode(response.Body)
	end)
	if not decodedOk then
		return nil, "The server sent invalid JSON.", status
	end

	return decoded, nil, status
end

-- Waits here instead of letting a request fail and look like a lost connection.
local function waitForBudget()
	while running do
		local now = os.time()
		while #requestTimes > 0 and now - requestTimes[1] >= 60 do
			table.remove(requestTimes, 1)
		end
		if #requestTimes < REQUEST_BUDGET then
			throttleLogged = false
			break
		end
		if not throttleLogged then
			throttleLogged = true
			addLog("info", "Pausing for Studio's request limit")
		end
		task.wait(math.max(1, 60 - (now - requestTimes[1])))
	end
	table.insert(requestTimes, os.time())
end

local function request(method, path, body)
	local result, err, status, code
	for _ = 1, 4 do
		waitForBudget()
		result, err, status, code = rawRequest(method, path, body)
		if result ~= nil or not isThrottled(err, status) then
			return result, err, status, code
		end
		-- Studio said slow down anyway: pause, then try again.
		if not throttleLogged then
			throttleLogged = true
			addLog("info", "Pausing for Studio's request limit")
		end
		task.wait(15)
	end
	return result, err, status, code
end

-- True when a request still belongs to the sync session that started it.
-- Without this a slow response from an old session can be applied after the
-- user stopped syncing or changed the address.
local function stillCurrent(token, serverAddress)
	return syncing and token == syncToken and baseUrl == serverAddress
end

-- Sorts a failed request into "throttled", "refused", "blocked", "offline", or "error".
local function classify(err, status)
	if isThrottled(err, status) then
		return "throttled"
	end
	if status == 401 or status == 403 then
		return "refused"
	end
	if status then
		return "error"
	end
	local lower = string.lower(tostring(err or ""))
	for _, word in ipairs({ "permission", "not allowed", "not enabled", "denied" }) do
		if string.find(lower, word, 1, true) then
			return "blocked"
		end
	end
	return "offline"
end

-- Remembers the project name and folder the server reports (if it does).
local function storeInfo(health)
	local project, folder, latest, version, place = "", "", "", "", ""
	if type(health) == "table" then
		if type(health.project) == "string" then
			project = health.project
		end
		if type(health.folder) == "string" then
			folder = health.folder
		end
		if type(health.latest) == "string" then
			latest = health.latest
		end
		if type(health.version) == "string" then
			version = health.version
		end
		if type(health.place) == "string" then
			place = health.place
		end
	end
	serverInfo.project = project
	serverInfo.folder = folder
	serverInfo.latest = latest
	serverInfo.version = version
	serverInfo.place = place
end

local function refreshInfo()
	local health = request("GET", "/health")
	if type(health) == "table" then
		storeInfo(health)
		updateGui()
	end
end

-- Logs only when the connection state actually changes.
local function setLink(state)
	if linkState == state then
		return
	end
	local previous = linkState
	linkState = state

	if state == "online" then
		serverDown = false
		problem = nil
		lastHttpError = nil
		local label = (hasBeenOnline and previous ~= nil) and "Reconnected" or "Connected"
		addLog("success", label, address)
		hasBeenOnline = true
		hideToast()
		task.spawn(refreshInfo)
		-- Everything is compared again after a gap; changes may have happened
		-- on both sides while the server was away.
		initialized = false
	else
		serverDown = true
		storeInfo(nil)
		if state == "refused" then
			problem = "refused"
			addLog("error", "Couldn't connect")
		elseif state == "blocked" then
			problem = "blocked"
			addLog("error", "Connection blocked")
		else
			problem = nil
			if hasBeenOnline then
				addLog("error", "Connection lost")
			elseif previous == nil then
				addLog("info", "Waiting for Tether")
			end
		end
	end
	updateGui()
end

local function markOnline()
	lastHttpError = nil
	if syncStats.busy then
		-- This window owns the folder again; compare everything afresh.
		syncStats.busy = false
		initialized = false
	end
	setLink("online")
end

local function handleRequestError(err, status, code)
	debugLog(err)
	if code == "busy" then
		-- Another Studio window is syncing this folder.  Quietly retry;
		-- queued edits stay queued in Studio until our turn comes.
		if not syncStats.busy then
			syncStats.busy = true
			addLog("error", "Another window", "Only one Studio can sync this folder.")
		end
		updateGui()
		return
	end
	local kind = classify(err, status)
	if kind == "throttled" then
		return -- Studio's request limit, not a lost connection
	elseif kind == "error" then
		-- The server answered, but this one request failed.
		if lastHttpError ~= status then
			lastHttpError = status
			addLog("error", "Couldn't sync a script")
		end
	else
		setLink(kind)
	end
end

-- Asks the server to zip the project's scripts (the same backup the
-- ``tether backup`` command makes).  Manual only: nothing backs up on its
-- own, and a backup never deletes anything.  ``done`` gets the server's
-- answer, or nil when the backup could not be made.
function backupNow(done, button)
	if syncStats.backingUp then
		-- One backup at a time; a second click would only race the first.
		return false
	end
	syncStats.backingUp = true
	local originalText = button and button.Text or nil
	if button then
		button.Text = "Backing up…"
	end
	local function finish(result)
		syncStats.backingUp = false
		if button then
			button.Text = originalText
		end
		if done then
			done(result)
		end
	end
	local result, err, status, code = request("POST", "/backup", {})
	if not result then
		handleRequestError(err, status, code)
		addLog("error", "Couldn't back up")
		finish(nil)
		return false
	end
	local files = tonumber(result.files) or 0
	if files == 0 then
		addLog("info", "No scripts to back up")
	else
		local detail = type(result.file) == "string" and result.file ~= "" and result.file or nil
		addLog("success", "Backed up", detail)
		showToast(
			"Backup created: "
				.. files
				.. (files == 1 and " script" or " scripts")
				.. "."
		)
	end
	finish(result)
	return true
end

-- Syncing scripts -----------------------------------------------------------

local connectScript
local createFromPath
local applyContent
local scheduleFlush
local queueSend
local renameStudioScript

-- Tries the next few ports when the server moved because its usual one was
-- busy.  A running plugin keeps the old address, so this is what lets it find
-- the server again without restarting Studio.
local function tryNearbyPorts()
	if isRemoteAddress(address) then
		return false
	end
	local host, portText = string.match(address, "^(.-):(%d+)$")
	local port = tonumber(portText)
	if not host or not port then
		return false
	end
	-- Looking is cheap but not free: Studio counts every request.  Once every
	-- half minute is often enough to catch a server that changed port.
	local now = os.time()
	if now - lastPortScan < 30 then
		return false
	end
	lastPortScan = now

	local token = syncToken
	local original = baseUrl
	local originalAddress = address
	for offset = 1, 10 do
		local candidate = port + offset
		if candidate > 65535 then
			break
		end
		baseUrl = "http://" .. host .. ":" .. candidate
		local health = request("GET", "/health")
		if token ~= syncToken or address ~= originalAddress then
			-- Syncing restarted, or the address was changed, while this probe
			-- was waiting.  Give the address back unless a newer address owns
			-- it now.
			if address == originalAddress then
				baseUrl = original
			end
			return false
		end
		if type(health) == "table" and health.authorized == true then
			address = host .. ":" .. candidate
			plugin:SetSetting("TetherAddress", address)
			ui.addressBox.Text = address
			baseUrl = "http://" .. address
			addLog("info", "Tether moved to port " .. candidate)
			updateGui()
			return true
		end
	end
	if address == originalAddress then
		baseUrl = original
	end
	return false
end

local function reportFailure(errors, what)
	if type(errors) ~= "table" then
		return
	end
	local shown = 0
	for _, item in ipairs(errors) do
		if type(item) == "table" then
			local detail = tostring(item.path or "")
			if item.error then
				detail = detail .. ": " .. tostring(item.error)
			end
			addLog("error", what or "Couldn't sync a script", detail)
			shown += 1
			if shown >= 3 then
				return
			end
		end
	end
end

local function findChild(parent, name, className)
	for _, child in ipairs(parent:GetChildren()) do
		if child.Name == name and (not className or child.ClassName == className) then
			return child
		end
	end
	return nil
end

local function splitPath(path)
	local parts = {}
	for part in string.gmatch(path, "[^/]+") do
		table.insert(parts, part)
	end
	return parts
end

-- Notes which extension a script's file uses, so a project written with
-- ".luau" files keeps that spelling when Studio saves it.
local function noteLanguage(script, path)
	if not script or type(path) ~= "string" then
		return
	end
	local _, _, language = scriptFileInfo(path)
	if language then
		languageHints[script] = language
	end
end

function applyContent(script, content)
	if pendingWrites[script] then
		-- The user edited this script and the change has not been sent yet.
		-- Replacing it with a disk copy the server compared against the older
		-- source would silently lose that edit.  Send the edit instead; the
		-- server turns it into a Review item if the disk also changed.
		return false
	end
	if script.Source == content then
		return false
	end
	ignoreSource[script] = content
	local ok = pcall(function()
		script.Source = content
	end)
	if not ok then
		ignoreSource[script] = nil
		return false
	end
	return true
end

-- Walks the folders in a path and returns the object the script belongs in.
-- GUI folders ("Menu (ScreenGui)") are made with the class in the name.
local function ensureContainer(path)
	local segments = splitPath(path)
	if #segments < 2 then
		return nil
	end
	local service = game:FindService(segments[1])
	if not service then
		return nil
	end
	local current = service
	for index = 2, #segments - 1 do
		local segment = segments[index]
		local encoded, className = string.match(segment, "^(.-) %(([%w_]+)%)$")
		if not encoded then
			encoded = segment
		end
		local name = decodeName(encoded)
		if not name then
			return nil
		end
		local child = findChild(current, name, className)
		if not child then
			local ok, instance = pcall(Instance.new, className or "Folder")
			if not ok then
				return nil
			end
			instance.Name = name
			instance.Parent = current
			child = instance
		end
		current = child
	end
	return current
end

function createFromPath(path, content)
	local segments = splitPath(path)
	if #segments < 2 then
		return nil
	end

	local serviceName = segments[1]
	if not SERVICE_SET[serviceName] then
		return nil
	end
	local service = game:FindService(serviceName)
	if not service then
		return nil
	end

	local current = service
	for index = 2, #segments - 1 do
		local segment = segments[index]
		local encoded, className = string.match(segment, "^(.-) %(([%w_]+)%)$")
		if not encoded then
			encoded = segment
		end
		local name = decodeName(encoded)
		if not name then
			return nil
		end
		local child = findChild(current, name, className)
		if not child then
			local ok, instance = pcall(Instance.new, className or "Folder")
			if not ok then
				return nil
			end
			instance.Name = name
			instance.Parent = current
			child = instance
		end
		current = child
	end

	-- The file name says what kind of script this is.
	local stem, className, language = scriptFileInfo(segments[#segments])
	if not stem then
		return nil
	end
	local scriptName = decodeName(stem)
	if not scriptName then
		return nil
	end

	local existing = findChild(current, scriptName, className)
	if existing and isScript(existing) then
		noteLanguage(existing, path)
		applyContent(existing, content)
		refreshMapping()
		return existing
	end

	local ok, newScript = pcall(Instance.new, className)
	if not ok then
		return nil
	end

	-- Marked before parenting so the "script added" handler won't send it back.
	createdFromDisk[newScript] = true
	languageHints[newScript] = language
	local setOk = pcall(function()
		newScript.Name = scriptName
		newScript.Source = content
		newScript.Parent = current
	end)
	createdFromDisk[newScript] = nil
	if not setOk then
		return nil
	end

	connectScript(newScript)
	pathToScript[path] = newScript
	scriptToPath[newScript] = path
	local key = scriptKey(path)
	if key then
		keyToScript[key] = newScript
		keyToPath[key] = path
	end
	knownPaths[newScript] = path
	return newScript
end

-- Applies a disk -> Studio change.  The script is found by its logical key,
-- so ".lua" and ".luau" are never mistaken for two scripts.
function applyDiskFile(path, content)
	local script = findScriptByPath(path)
	if script then
		noteLanguage(script, path)
		local changed = applyContent(script, content)
		refreshMapping()
		-- Remember Studio's spelling, not the disk one: ".luau" on disk and
		-- ".lua" in Studio are the same script, not a move.
		knownPaths[script] = scriptToPath[script] or path
		return script, changed
	end
	return createFromPath(path, content), true
end

function deleteStudioScript(path)
	local script = findScriptByPath(path)
	if not script then
		return false
	end
	deletingFromDisk[script] = true
	pendingWrites[script] = nil
	pendingRenames[script] = nil
	local ok = pcall(function()
		script:Destroy()
	end)
	deletingFromDisk[script] = nil
	refreshMapping()
	return ok
end

-- Moves a Studio script to a new path without losing its identity.
function renameStudioScript(fromPath, toPath, content)
	local script = findScriptByPath(fromPath)
	if not script then
		if type(content) == "string" then
			return createFromPath(toPath, content)
		end
		return nil
	end
	local segments = splitPath(toPath)
	if #segments < 2 then
		return nil
	end
	local stem = segments[#segments]
	local encodedStem, wantedClass = scriptFileInfo(stem)
	local name = decodeName(encodedStem)
	if not name then
		return nil
	end

	if wantedClass and script.ClassName ~= wantedClass then
		-- The file changed kind ("Foo.lua" to "Foo.server.lua").  A script's
		-- class cannot be changed in place, so make the right one; keeping
		-- the old class would send the wrong kind back to disk.
		local okSource, source = pcall(function()
			return script.Source
		end)
		if type(content) == "string" and not pendingWrites[script] then
			-- A queued Studio edit still wins; the server will make a Review
			-- item if the disk copy changed as well.
			source = content
		elseif not okSource or type(source) ~= "string" then
			return nil
		end
		-- Make the right kind first.  If that fails, the old script is still
		-- there instead of being lost.
		local replacement = createFromPath(toPath, source)
		if not replacement then
			return nil
		end
		-- Mark the destroy as Tether's own move, so it is not sent as a delete.
		deletingFromDisk[script] = true
		pcall(function()
			script:Destroy()
		end)
		deletingFromDisk[script] = nil
		refreshMapping()
		return replacement
	end

	local parent = ensureContainer(toPath)
	if not parent then
		return nil
	end

	movingFromDisk[script] = true
	pendingRenames[script] = nil
	local ok = pcall(function()
		script.Name = name
		script.Parent = parent
	end)
	movingFromDisk[script] = nil
	if not ok then
		return nil
	end
	noteLanguage(script, toPath)
	knownPaths[script] = toPath
	if type(content) == "string" then
		applyContent(script, content)
	end
	refreshMapping()
	return script
end

function connectScript(script)
	if scriptConnections[script] then
		return
	end

	local changed = script.Changed:Connect(function(property)
		if not syncing then
			return
		end
		if property == "Source" then
			local applied = ignoreSource[script]
			if applied ~= nil then
				if script.Source == applied then
					ignoreSource[script] = nil
					return
				end
				ignoreSource[script] = nil
			end
			queueSend(script)
		elseif property == "Name" or property == "Parent" then
			if movingFromDisk[script] then
				return
			end
			local before = scriptToPath[script]
			refreshMapping()
			if before then
				local after = scriptToPath[script]
				if after and after ~= before then
					if not pendingRenames[script] then
						pendingRenames[script] = before
						unsent[script] = true
					end
					scheduleFlush()
				elseif not after then
					-- Moved outside the synced services (or renamed to a name
					-- Tether can't encode).  Keep the disk file instead of
					-- treating the move as a deletion.
					excludedPaths[before] = true
					initialized = false
					addLog(
						"info",
						"Left on disk",
						before .. " (moved outside the synced services)",
						before
					)
				end
			end
		end
	end)

	local destroying = script.Destroying:Connect(function()
		local pair = scriptConnections[script]
		if pair then
			if pair.changed then
				pair.changed:Disconnect()
			end
			if pair.destroying then
				pair.destroying:Disconnect()
			end
		end
		local path = scriptToPath[script]
		if syncing and path and not deletingFromDisk[script] then
			pendingDeletes[path] = true
			unsent[path] = true
			scheduleFlush()
		end
		scriptConnections[script] = nil
		scriptToPath[script] = nil
		pendingWrites[script] = nil
		pendingRenames[script] = nil
		knownPaths[script] = nil
		for knownPath, value in pairs(pathToScript) do
			if value == script then
				pathToScript[knownPath] = nil
			end
		end
		for key, value in pairs(keyToScript) do
			if value == script then
				keyToScript[key] = nil
				keyToPath[key] = nil
			end
		end
	end)

	scriptConnections[script] = {
		changed = changed,
		destroying = destroying,
	}
end

-- Sends scripts in a few large requests instead of one request each.
local function sendItems(items)
	if batchSupported then
		local result, err, status, code = request("POST", "/studio-changes", { files = items })
		if result then
			return true, result
		end
		if status ~= 404 then
			handleRequestError(err, status, code)
			return false
		end
		batchSupported = false -- an older server: fall back to one at a time
	end
	for _, item in ipairs(items) do
		local result, err, status, code = request("POST", "/studio-change", item)
		if not result then
			handleRequestError(err, status, code)
			return false
		end
	end
	return true
end

local function noteRoutes(result)
	if type(result) ~= "table" or type(result.routes) ~= "table" then
		return
	end
	local changed = false
	for _, route in ipairs(result.routes) do
		if type(route) == "table" and type(route.from) == "string" and type(route.to) == "string" then
			local script = findScriptByPath(route.from)
			if script then
				noteLanguage(script, route.to)
				changed = true
			end
		end
	end
	if changed then
		refreshMapping()
	end
end

local function sendScripts(list, token, serverAddress)
	token = token or syncToken
	serverAddress = serverAddress or baseUrl
	local items, bytes, sent = {}, 0, 0
	for _, script in ipairs(list) do
		local path = scriptToPath[script]
		if path and script.Parent then
			local ok, source = pcall(function()
				return script.Source
			end)
			if not ok then
				addLog("error", "Couldn't read a script", tostring(script:GetFullName()))
			else
				if #items >= BATCH_FILES or (#items > 0 and bytes + #source > BATCH_BYTES) then
					if not stillCurrent(token, serverAddress) then
						-- Stop before the next batch goes to a new address.
						return false, sent
					end
					local done, result = sendItems(items)
					if not done then
						return false, sent
					end
					noteRoutes(result)
					reportFailure(type(result) == "table" and result.errors or nil, "Couldn't save a script")
					sent += #items
					items, bytes = {}, 0
				end
				table.insert(items, { path = path, content = source })
				bytes += #source
			end
		end
	end
	if #items > 0 then
		if not stillCurrent(token, serverAddress) then
			return false, sent
		end
		local done, result = sendItems(items)
		if not done then
			return false, sent
		end
		noteRoutes(result)
		reportFailure(type(result) == "table" and result.errors or nil, "Couldn't save a script")
		sent += #items
	end
	return true, sent
end

local function flushChanges()
	refreshMapping()
	local token = syncToken
	local serverAddress = baseUrl
	if not stillCurrent(token, serverAddress) then
		return
	end
	if placeChanged() then
		return
	end
	-- Every local edit this flush takes should come off the "waiting" list
	-- when it finishes; edits made while it runs stay listed.
	local settled = true

	-- Renaming a folder changes the path of every script inside it without
	-- firing those scripts' own events.  Compare with the path the server
	-- last knew, so the flush sends a move instead of creating a second file
	-- and leaving the old one behind.
	for script, before in pairs(knownPaths) do
		local after = scriptToPath[script]
		if after and after ~= before and not pendingRenames[script] then
			pendingRenames[script] = before
			unsent[script] = true
		end
	end
	local carried = {}
	for key in pairs(unsent) do
		carried[key] = true
	end

	-- Deletes go first, so a new script may reuse an old name.
	local deletes = {}
	for path in pairs(pendingDeletes) do
		table.insert(deletes, path)
	end
	if #deletes > BULK_DELETE_FILES then
		-- Too many to send as an ordinary delete.  Forget the queue and let
		-- a fresh comparison turn this into one Review question; the scripts
		-- are already gone in Studio, so the compare still sees them.
		pendingDeletes = {}
		settled = false
		initialized = false
	elseif #deletes > 0 then
		local result, err, status, code = request("POST", "/studio-deletes", { paths = deletes })
		if not result then
			if status == 409 then
				-- The server also guards against a large delete.  Forget the
				-- queue and let its comparison ask the question.
				pendingDeletes = {}
				settled = false
				initialized = false
			elseif status ~= 404 then
				handleRequestError(err, status, code)
				-- Keep the deletes queued and compare everything again.
				settled = false
				initialized = false
			else
				for _, path in ipairs(deletes) do
					pendingDeletes[path] = nil
				end
			end
		else
			for _, path in ipairs(deletes) do
				pendingDeletes[path] = nil
			end
			reportFailure(result.errors, "Couldn't remove a file")
			if tonumber(result.deleted) and tonumber(result.deleted) > 0 then
				local removed = tonumber(result.deleted)
				addLog(
					"sent",
					"Removed",
					removed == 1 and deletes[1] or (removed .. " files"),
					removed == 1 and deletes[1] or nil
				)
			end
		end
	end

	if not stillCurrent(token, serverAddress) then
		return
	end

	-- Renames, so the following writes go to the new name.
	local renames = {}
	local failedScripts = {}
	for script, before in pairs(pendingRenames) do
		local after = scriptToPath[script]
		if script.Parent and after and after ~= before then
			table.insert(renames, { from = before, to = after })
		elseif before and not script.Parent then
			pendingDeletes[before] = true
		end
	end
	pendingRenames = {}
	if #renames > 0 then
		local index = 1
		while index <= #renames do
			local chunk = {}
			for position = index, math.min(index + 399, #renames) do
				table.insert(chunk, renames[position])
			end
			local result, err, status, code = request("POST", "/studio-renames", { renames = chunk })
			if not result then
				if status ~= 404 then
					handleRequestError(err, status, code)
					-- The rename is still visible in Studio; compare again.
					settled = false
					initialized = false
				end
				break
			end
			if type(result.errors) == "table" then
				reportFailure(result.errors, "Couldn't rename a file")
				for _, item in ipairs(result.errors) do
					if type(item) == "table" and type(item.path) == "string" then
						failedScripts[item.path] = true
					end
				end
			end
			for _, move in ipairs(chunk) do
				if not failedScripts[move.to] and not failedScripts[move.from] then
					local script = pathToScript[move.to] or findScriptByPath(move.to)
					if script then
						knownPaths[script] = scriptToPath[script] or move.to
					end
				end
			end
			index += 400
		end
	end

	if not stillCurrent(token, serverAddress) then
		return
	end

	-- Writes last, with the new names.
	local list = {}
	for script in pairs(pendingWrites) do
		if script.Parent and scriptToPath[script] then
			local path = scriptToPath[script]
			local failed = false
			for from in pairs(failedScripts) do
				if scriptKey(from) == scriptKey(path) then
					failed = true
					break
				end
			end
			if not failed then
				table.insert(list, script)
			end
		end
	end
	pendingWrites = {}
	if #list > 0 then
		local ok, sent = sendScripts(list, token, serverAddress)
		if ok then
			markOnline()
			for _, script in ipairs(list) do
				knownPaths[script] = scriptToPath[script]
			end
			if sent == 1 then
				addLog("sent", "Sent", scriptToPath[list[1]], scriptToPath[list[1]])
			elseif sent > 1 then
				addLog("sent", "Sent", sent .. " scripts")
			end
		else
			-- The source is still in Studio; compare everything again so the
			-- edit is not left waiting for a retry that never comes.
			settled = false
			initialized = false
		end
	end

	if settled then
		-- Everything this flush handled is on the server now.
		for key in pairs(carried) do
			unsent[key] = nil
		end
		syncStats.last = os.time()
	end

	-- A delete that was queued by a failed rename goes out now.
	if next(pendingDeletes) ~= nil then
		scheduleFlush()
	end
end

function scheduleFlush()
	if flushScheduled then
		return
	end
	flushScheduled = true
	-- Wait 0.5 seconds so a burst of typing becomes one send.
	task.delay(0.5, function()
		flushScheduled = false
		if not syncing then
			pendingWrites, pendingRenames, pendingDeletes = {}, {}, {}
			return
		end
		local ok, err = pcall(flushChanges)
		if not ok then
			addLog("error", "Couldn't send a change", tostring(err))
		end
	end)
end

function queueSend(script)
	pendingWrites[script] = true
	unsent[script] = true
	scheduleFlush()
end

local function connectExistingScripts()
	for _, serviceName in ipairs(SERVICES) do
		local service = game:FindService(serviceName)
		if service then
			for _, instance in ipairs(service:GetDescendants()) do
				if isScript(instance) then
					connectScript(instance)
				end
			end
		end
	end
end

local function connectServices()
	for _, serviceName in ipairs(SERVICES) do
		local service = game:FindService(serviceName)
		if service then
			table.insert(connections, service.DescendantAdded:Connect(function(instance)
				if not syncing or not isScript(instance) then
					return
				end
				connectScript(instance)
				if createdFromDisk[instance] or movingFromDisk[instance] then
					createdFromDisk[instance] = nil
					return
				end
				queueSend(instance)
			end))
		end
	end
end

-- Every script in Studio that Tether can see, as {path, content, script}.
local function collectStudioFiles()
	skippedScripts, skippedNames = refreshMapping()
	local files = {}
	for script, path in pairs(scriptToPath) do
		if script.Parent then
			local ok, source = pcall(function()
				return script.Source
			end)
			if ok and type(source) == "string" then
				table.insert(files, { path = path, content = source })
			end
		end
	end
	table.sort(files, function(left, right)
		return left.path < right.path
	end)
	return files
end

local function applyPlan(plan)
	if type(plan) ~= "table" then
		return
	end

	-- The disk file may use another extension (.luau) than Studio's name.
	if type(plan.paths) == "table" then
		for studioPath, diskPath in pairs(plan.paths) do
			if type(diskPath) == "string" then
				local script = pathToScript[studioPath] or findScriptByPath(studioPath)
				noteLanguage(script, diskPath)
			end
		end
		refreshMapping()
	end
	if type(plan.routes) == "table" then
		for _, route in ipairs(plan.routes) do
			if type(route) == "table" and type(route.from) == "string" then
				noteLanguage(findScriptByPath(route.from), route.to)
			end
		end
		refreshMapping()
	end

	-- The file was renamed on disk while Tether was off: move the script
	-- instead of deleting it and making a new one.
	if type(plan.renames) == "table" then
		for _, move in ipairs(plan.renames) do
			if type(move) == "table"
				and type(move.from) == "string"
				and type(move.to) == "string"
			then
				local content = type(move.content) == "string" and move.content or nil
				local movedScript = renameStudioScript(move.from, move.to, content)
				if movedScript then
					-- Keep the real extension (.luau) when the disk file uses it.
					local diskPath = type(plan.paths) == "table" and plan.paths[move.to] or nil
					noteLanguage(movedScript, diskPath)
					addLog("received", "Moved", move.from .. " -> " .. move.to, move.to)
				end
			end
		end
	end

	if type(plan.toStudio) == "table" then
		for _, entry in ipairs(plan.toStudio) do
			if type(entry) == "table"
				and type(entry.path) == "string"
				and type(entry.content) == "string"
			then
				local script = applyDiskFile(entry.path, entry.content)
				if script then
					addLog("received", "Received", entry.path, entry.path)
				end
			end
		end
	end

	if type(plan.deleteStudio) == "table" then
		for _, path in ipairs(plan.deleteStudio) do
			if type(path) == "string" and deleteStudioScript(path) then
				addLog("received", "Removed", path, path)
			end
		end
	end

	reportFailure(plan.errors, "Couldn't sync a script")

	if type(plan.review) == "table" then
		reviewItems = plan.review
	else
		reviewItems = {}
	end
	bulkDelete = type(plan.bulkDelete) == "table" and plan.bulkDelete or nil
	renderReview()

	if reviewCount() > 0 then
		if not reviewNoticeShown then
			reviewNoticeShown = true
			addLog("info", "Needs review", reviewCount() .. " script(s) changed on both sides")
		end
	else
		reviewNoticeShown = false
	end
end

-- Compares base, disk, and Studio.  Large projects are sent in pages so one
-- request never gets too big; the server remembers the earlier pages.
local function reconcileOnce()
	local token = syncToken
	local serverAddress = baseUrl
	refreshMapping()
	connectExistingScripts()
	local files = collectStudioFiles()
	local total = #files
	syncStats.total = total
	syncStats.done = 0
	syncStats.scripts = total
	-- Name this place on the first page only: the server remembers the
	-- place the folder was last synced with and asks before a different
	-- one takes over.  Confirming that ask is a one-shot flag.
	local placeInfo = { id = "0", name = "" }
	local okPlaceId, placeIdNow = pcall(function()
		return game.PlaceId
	end)
	if okPlaceId and placeIdNow ~= nil then
		placeInfo.id = tostring(placeIdNow)
	end
	local okPlaceName, placeNameNow = pcall(function()
		return game.Name
	end)
	if okPlaceName and type(placeNameNow) == "string" then
		placeInfo.name = placeNameNow
	end
	local confirmPlace = syncStats.confirmPlace == true
	syncStats.confirmPlace = false
	local passEpoch = nil
	updateGui()
	local index = 1
	local first = true
	local last = total == 0
	local excluded = {}
	for path in pairs(excludedPaths) do
		table.insert(excluded, path)
	end

	repeat
		local chunk, bytes = {}, 0
		while index <= total and #chunk < BATCH_FILES do
			local item = files[index]
			if #chunk > 0 and bytes + #item.content > BATCH_BYTES then
				break
			end
			table.insert(chunk, { path = item.path, content = item.content })
			bytes += #item.content
			index += 1
		end
		last = index > total

		syncStats.done = math.min(index - 1, total)
		updateGui()

		if not stillCurrent(token, serverAddress) then
			-- Syncing was stopped or restarted; leave the newer pass alone.
			return false
		end

		local plan, err, status, code = request("POST", "/reconcile", {
			files = chunk,
			complete = last,
			skipped = skippedScripts,
			excluded = excluded,
			start = first,
			epoch = serverEpoch,
			place = first and placeInfo or nil,
			confirmPlace = first and confirmPlace or nil,
		})
		if not plan then
			if status == 409
				and string.find(string.lower(tostring(err or "")), "restarted", 1, true)
			then
				-- Our epoch is stale; forget it so the next pass learns
				-- the new run's instead of being refused forever.
				serverEpoch = nil
			end
			handleRequestError(err, status, code)
			return false
		end
		if not stillCurrent(token, serverAddress) then
			-- The response belongs to a session that has since ended.  Never
			-- apply its deletes or writes to the new session.
			return false
		end
		first = false
		markOnline()
		if type(plan.placeChanged) == "table" then
			-- A different place is open.  The server changed nothing;
			-- stop and let the user choose in the Review tab.
			syncStats.placePrompt = plan.placeChanged
			stopSync()
			addLog("error", "Different place open")
			return false
		end
		if type(plan.error) == "string" and plan.error ~= "" then
			-- The server could not compare the folder at all (for example,
			-- two files differ only in case).  Do not pretend it worked.
			addLog("error", "Couldn't compare", plan.error)
			reportFailure(plan.errors, "Couldn't sync a script")
			return false
		end
		if type(plan.epoch) == "string" then
			if passEpoch ~= nil and plan.epoch ~= passEpoch then
				-- The server restarted mid-pass; these pages do not belong
				-- to one comparison.  Start again against the new run.
				serverEpoch = plan.epoch
				initialized = false
				return false
			end
			passEpoch = plan.epoch
			serverEpoch = plan.epoch
		end
		applyPlan(plan)
		if last then
			local revision = tonumber(plan.revision)
			if revision then
				lastRevision = revision
			end
		end
		task.wait()
	until last

	-- Cards that are gone no longer need a remembered diff.
	local openCards = {}
	for _, item in ipairs(reviewItems) do
		if type(item.path) == "string" then
			openCards[item.path] = true
		end
	end
	for path in pairs(reviewPanels) do
		if not openCards[path] then
			reviewPanels[path] = nil
		end
	end

	if skippedScripts > 0 then
		local shown = {}
		for index = 1, math.min(#skippedNames, 5) do
			table.insert(shown, skippedNames[index])
		end
		local detail = table.concat(shown, ", ")
		if #skippedNames > 5 then
			detail = detail .. ", ..."
		end
		addLog(
			"error",
			"Skipped " .. skippedScripts .. " script(s)",
			"Too long for a file name: " .. detail
		)
	end
	-- The whole Studio state is known to the server now.  Remember each
	-- script's path so a later folder rename is seen as a move, not a new file.
	refreshMapping()
	for script, path in pairs(scriptToPath) do
		knownPaths[script] = path
	end
	syncStats.done = total
	unsent = {}
	syncStats.last = os.time()
	initialized = true
	return true
end

-- Two overlapping passes would interleave "start" and "complete" and could
-- delete a script the other pass is still uploading, so only one runs.
function reconcileAll()
	if reconciling then
		return true
	end
	reconciling = true
	local ok, result = pcall(reconcileOnce)
	reconciling = false
	if not ok then
		error(result, 0)
	end
	return result
end

function resolveConflict(path, choice)
	if type(path) ~= "string" then
		return
	end
	local body = { path = path, choice = choice }
	if choice == "studio" then
		-- Send what Studio has now, not the copy from when the Review item
		-- was created; the user may have edited it since.
		local script = findScriptByPath(path)
		if script then
			local ok, source = pcall(function()
				return script.Source
			end)
			if ok and type(source) == "string" then
				body.content = source
			end
		end
	end
	local token = syncToken
	local serverAddress = baseUrl
	local result, err, status, code = request("POST", "/resolve", body)
	if not stillCurrent(token, serverAddress) then
		-- Syncing was stopped or the address changed while the server was
		-- answering.  Applying this to Studio would act on an old session.
		return
	end
	if not result then
		handleRequestError(err, status, code)
		return
	end
	if not result.ok then
		addLog("error", "Couldn't resolve", tostring(result.error or ""))
		return
	end
	if type(result.applyStudio) == "table" then
		-- The user chose the disk side on purpose, so a Studio edit still
		-- waiting to be sent must not win over that decision.
		local script = findScriptByPath(result.applyStudio.path)
		if script then
			pendingWrites[script] = nil
		end
		applyDiskFile(result.applyStudio.path, result.applyStudio.content)
	end
	if type(result.deleteStudio) == "table" then
		for _, item in ipairs(result.deleteStudio) do
			deleteStudioScript(item)
		end
	end
	for index = #reviewItems, 1, -1 do
		if reviewItems[index].path == path then
			table.remove(reviewItems, index)
		end
	end
	reviewPanels[path] = nil
	renderReview()
	addLog("success", choice == "studio" and "Kept Studio" or "Kept disk", path, path)
end

function decideBulkDelete(remove)
	if not bulkDelete then
		return
	end
	bulkDelete = nil
	local token = syncToken
	local serverAddress = baseUrl
	local plan, err, status, code = request("POST", "/reconcile", {
		files = {},
		complete = true,
		confirmDeletes = remove == true,
		keepDeletes = remove ~= true,
	})
	if not stillCurrent(token, serverAddress) then
		-- A newer session owns the folder now; its own comparison decides.
		return
	end
	if not plan then
		handleRequestError(err, status, code)
		renderReview()
		return
	end
	local revision = tonumber(plan.revision)
	if revision then
		lastRevision = revision
	end
	if type(plan.epoch) == "string" then
		serverEpoch = plan.epoch
	end
	applyPlan(plan)
	addLog("info", remove and "Deleted both ways" or "Kept both sides")
	unsent = {}
end

local function applyChanges()
	local token = syncToken
	local serverAddress = baseUrl
	local data, err, status, code = request("GET", "/changes?since=" .. lastRevision)
	if not stillCurrent(token, serverAddress) then
		-- A slow response from an old session must not be written into
		-- Studio or acknowledged to the server now configured.
		return false, 0
	end
	if not data then
		handleRequestError(err, status, code)
		if status and status >= 500 then
			-- The server is answering but cannot serve changes; compare again.
			initialized = false
		end
		return false, 0
	end
	if type(data) ~= "table" then
		return false, 0
	end

	markOnline()
	if type(data.epoch) == "string" then
		if serverEpoch ~= nil and data.epoch ~= serverEpoch then
			-- The server restarted.  Its revision numbers start again, so the
			-- old number would hide every new change.  Compare everything.
			serverEpoch = data.epoch
			lastRevision = 0
			initialized = false
			return true, 0
		end
		serverEpoch = data.epoch
	end
	if data.reset then
		-- The change list is too old to replay; compare everything again.
		lastRevision = 0
		initialized = false
		return true, 0
	end

	local changes = type(data.changes) == "table" and data.changes or {}
	local failed = 0
	for index, change in ipairs(changes) do
		if type(change) == "table" then
			if change.kind == "delete" and type(change.path) == "string" then
				if deleteStudioScript(change.path) then
					addLog("received", "Removed", change.path, change.path)
				end
			elseif change.kind == "rename"
				and type(change.from) == "string"
				and type(change.to) == "string"
			then
				if renameStudioScript(change.from, change.to, change.content) then
					addLog("received", "Renamed", change.to, change.to)
				else
					failed += 1
					addLog("error", "Couldn't rename", change.to)
				end
			elseif type(change.path) == "string" and type(change.content) == "string" then
				local script = applyDiskFile(change.path, change.content)
				if script then
					addLog("received", "Received", change.path, change.path)
				else
					failed += 1
					addLog("error", "Couldn't update", change.path, change.path)
				end
			end
		end
		if index % 50 == 0 then
			task.wait()
			if not stillCurrent(token, serverAddress) then
				-- The rest of this page belongs to an old session.  Compare
				-- everything again in the new one instead of applying it.
				initialized = false
				return true, index
			end
		end
	end

	if failed > 0 then
		-- Acknowledging would tell the server that Studio now has content it
		-- never received, and the next comparison would trust that.  Compare
		-- everything again instead, with the change still on the server.
		initialized = false
		return true, #changes
	end

	if not stillCurrent(token, serverAddress) then
		-- Applied, but a new session has started: compare everything again
		-- instead of acknowledging the old revision to the new server.
		initialized = false
		return true, #changes
	end

	-- Studio now matches the server's copy of these scripts.
	if #changes > 0 then
		syncStats.last = os.time()
	end

	local revision = tonumber(data.revision)
	if revision and revision >= lastRevision then
		lastRevision = revision
		local ack, ackErr, ackStatus = request("POST", "/changes/ack", { revision = revision })
		if not ack then
			handleRequestError(ackErr, ackStatus)
		end
	end
	return true, #changes
end

local function syncLoop(token)
	local failures = 0
	while syncing and token == syncToken do
		if placeChanged() then
			return
		end
		local now = os.time()
		if serverDown and now - lastRetry < 5 then
			task.wait(1)
		else
			lastRetry = now
			local pause = 1
			local ok, loopErr = pcall(function()
				if not initialized then
					if reconcileAll() then
						failures = 0
					else
						-- Back off instead of starting over every second.
						failures += 1
						pause = math.min(30, 2 ^ failures)
						if serverDown and tryNearbyPorts() then
							failures = 0
							pause = 0
						end
					end
				else
					local applied, count = applyChanges()
					if applied then
						failures = 0
						if count > 0 then
							pause = 0 -- more changes may be waiting
						end
					end
				end
			end)
			if not ok then
				if not loopErrorLogged then
					loopErrorLogged = true
					addLog("error", "Sync paused", tostring(loopErr))
				end
				pause = math.max(pause, 2)
			end
			if syncStats.busy then
				-- Another window owns the folder; check back every 5 seconds.
				pause = math.max(pause, 5)
			end
			task.wait(pause)
		end
		updateGui()
	end
end

function startSync()
	syncing = true
	syncToken += 1
	local token = syncToken

	initialized = false
	serverDown = true
	linkState = nil
	problem = nil
	lastHttpError = nil
	lastRetry = 0
	batchSupported = true
	lastRevision = 0
	serverEpoch = nil
	reviewItems = {}
	reviewPanels = {}
	syncStats.total = 0
	syncStats.done = 0
	syncStats.scripts = 0
	syncStats.place = placeIdentity()
	syncStats.placePrompt = nil
	syncStats.busy = false
	syncStats.takeover = false
	unsent = {}
	bulkDelete = nil
	reviewNoticeShown = false
	skippedScripts = 0
	skippedNames = {}
	excludedPaths = {}
	loopErrorLogged = false
	pendingWrites = {}
	pendingRenames = {}
	pendingDeletes = {}
	knownPaths = setmetatable({}, { __mode = "k" })
	flushScheduled = false
	ignoreSource = {}

	hideToast()
	connectServices()
	renderReview()
	updateGui()

	task.spawn(function()
		syncLoop(token)
	end)
end

function stopSync()
	if not syncing then
		return
	end

	-- Don't offer to reconnect right after a deliberate disconnect.
	serverFound = linkState == "online"
	syncing = false
	syncToken += 1

	for _, connection in ipairs(connections) do
		connection:Disconnect()
	end
	connections = {}

	for _, pair in pairs(scriptConnections) do
		if pair.changed then
			pair.changed:Disconnect()
		end
		if pair.destroying then
			pair.destroying:Disconnect()
		end
	end
	scriptConnections = {}

	pendingWrites = {}
	pendingRenames = {}
	pendingDeletes = {}
	flushScheduled = false
	ignoreSource = {}
	initialized = false
	unsent = {}
	syncStats.place = ""
	syncStats.busy = false
	syncStats.takeover = false
	linkState = nil
	problem = nil
	lastRevision = 0
	reviewItems = {}
	reviewPanels = {}
	bulkDelete = nil
	renderReview()
	updateGui()
end


-- Address and key changes ---------------------------------------------------

local function applyAddress(text)
	local normalized = normalizeAddress(text)
	if not normalized then
		addLog("error", "Address isn't valid")
		ui.addressBox.Text = address
		return
	end
	if normalized == address then
		ui.addressBox.Text = address
		return
	end

	address = normalized
	baseUrl = "http://" .. address
	ui.addressBox.Text = address
	plugin:SetSetting("TetherAddress", address)
	serverFound = false
	problem = nil
	storeInfo(nil)
	hideToast()

	if syncing then
		stopSync()
		startSync()
	end
	updateGui()
end

local function applyKey(text)
	text = trim(text)
	if text ~= "" and not text:match("^[%w%-_]+$") then
		addLog("error", "Key isn't valid")
		showKeyMasked()
		return
	end
	accessKey = text
	plugin:SetSetting("TetherKey", accessKey)
	problem = nil
	showKeyMasked()

	if syncing then
		stopSync()
		startSync()
	end
	updateGui()
end

-- Wiring --------------------------------------------------------------------

-- Everything a bug report needs, except the access key.
local function diagnosticsText()
	local lines = {}
	local function add(text)
		lines[#lines + 1] = text
	end

	local placeName, placeId = "unknown", "?"
	local okName, name = pcall(function()
		return game.Name
	end)
	if okName and type(name) == "string" then
		placeName = name
	end
	local okId, id = pcall(function()
		return game.PlaceId
	end)
	if okId and id ~= nil then
		placeId = tostring(id)
	end

	add("Tether diagnostics")
	add("Plugin: v" .. TETHER_VERSION)
	add("Server: " .. (serverInfo.version ~= "" and ("v" .. serverInfo.version) or "unknown"))
	add("Address: " .. address)
	add("State: " .. tostring(linkState or "off"))
	add("Syncing: " .. tostring(syncing))
	add("Project: " .. (serverInfo.project ~= "" and serverInfo.project or "(none)"))
	add("Folder: " .. (serverInfo.folder ~= "" and serverInfo.folder or "(unknown)"))
	add("Place: " .. placeName .. " (" .. placeId .. ")")
	add("Last synced with: " .. (serverInfo.place ~= "" and serverInfo.place or "(not synced yet)"))
	add("Waiting to send: " .. unsentCount())
	add("Needs review: " .. reviewCount())
	if syncStats.busy then
		add("Busy: another Studio window is syncing this folder")
	end
	add("")
	add("Recent activity")

	local shown = 0
	for index = #logRows, 1, -1 do
		if shown >= 15 then
			break
		end
		local entry = logRows[index]
		local line = formatClock(entry.stamp) .. "  " .. tostring(entry.label or entry.kind)
		if type(entry.detail) == "string" and entry.detail ~= "" then
			line = line .. " - " .. entry.detail
		end
		add(line)
		shown += 1
	end
	if shown == 0 then
		add("(nothing yet)")
	end
	return table.concat(lines, "\n")
end

connectGui(studio.ThemeChanged, applyTheme)

connectGui(ui.connectButton.MouseButton1Click, function()
	if syncing then
		stopSync()
	else
		startSync()
	end
	plugin:SetSetting("TetherSyncing", syncing)
end)

connectGui(ui.takeoverButton.MouseButton1Click, function()
	-- The next request asks the server to hand this folder to this window.
	syncStats.takeover = true
	initialized = false
	updateGui()
end)

connectGui(ui.syncAllButton.MouseButton1Click, function()
	if ui.syncAllState.disabled then
		return
	end
	task.spawn(reconcileAll)
end)

connectGui(ui.clearButton.MouseButton1Click, clearLog)

connectGui(ui.diagnosticsButton.MouseButton1Click, function()
	copyText(diagnosticsText(), "Diagnostics")
end)

connectGui(ui.backupButton.MouseButton1Click, function()
	backupNow(nil, ui.backupButton)
end)

connectGui(ui.projectPill.MouseButton1Click, function()
	selectTab("settings")
end)

ui.notifySwitch.onChange = function(value)
	notifyEnabled = value
	plugin:SetSetting("TetherNotify", value)
	if not value then
		hideToast()
	end
end

ui.autoSwitch.onChange = function(value)
	autoConnect = value
	plugin:SetSetting("TetherAutoConnect", value)
end

connectGui(ui.resetButton.MouseButton1Click, function()
	applyAddress(DEFAULT_ADDRESS)
end)

connectGui(ui.addressBox.Focused, function()
	ui.addressStroke.Color = palette.accent
end)

connectGui(ui.addressBox.FocusLost, function()
	ui.addressStroke.Color = palette.border
	applyAddress(ui.addressBox.Text)
end)

connectGui(ui.keyBox.Focused, function()
	ui.keyStroke.Color = palette.accent
	ui.keyBox.Text = accessKey
end)

connectGui(ui.keyBox.FocusLost, function()
	ui.keyStroke.Color = palette.border
	local text = trim(ui.keyBox.Text)
	if text == MASK or text == accessKey then
		showKeyMasked()
	else
		applyKey(text)
	end
end)

connectGui(ui.toastAccept.MouseButton1Click, function()
	hideToast()
	if not syncing then
		startSync()
		plugin:SetSetting("TetherSyncing", true)
	end
end)

connectGui(ui.toastDismiss.MouseButton1Click, hideToast)

local toolbar = plugin:CreateToolbar("Tether")
local toolbarButton = toolbar:CreateButton("Tether", "Open or close the Tether window", "")
toolbarButton:SetActive(widget.Enabled)

connectGui(toolbarButton.Click, function()
	widget.Enabled = not widget.Enabled
end)

connectGui(widget:GetPropertyChangedSignal("Enabled"), function()
	toolbarButton:SetActive(widget.Enabled)
	if widget.Enabled then
		ui.relayout()
		updateGui()
	end
end)

-- While not syncing, quietly look for a running server every few seconds.
task.spawn(function()
	while running do
		if not syncing then
			local health, err, status = request("GET", "/health")
			if health then
				problem = nil
				storeInfo(health)
				if not serverFound then
					serverFound = true
					promptConnect()
				end
			else
				local kind = classify(err, status)
				serverFound = false
				storeInfo(nil)
				problem = (kind == "refused" or kind == "blocked") and kind or nil
				hideToast()
			end
			updateGui()
		end
		task.wait(3)
	end
end)

-- Keep the "5s" style timestamps fresh while the window is open.
task.spawn(function()
	while running do
		task.wait(1)
		if widget.Enabled then
			for _, entry in ipairs(logRows) do
				entry.time.Text = formatAgo(entry.stamp)
			end
			updateGui()
		end
	end
end)

refreshMapping()
selectTab("sync")
updateGui()

if autoConnect and plugin:GetSetting("TetherSyncing") == true then
	startSync()
end

plugin.Unloading:Connect(function()
	running = false
	stopSync()
	for _, connection in ipairs(guiConnections) do
		connection:Disconnect()
	end
	guiConnections = {}
	widget:Destroy()
end)