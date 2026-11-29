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
local PAD = 14
local GAP = 10
local FIXED_HEIGHT = 308 -- header + connection card + stats + footer + gaps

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

-- Address handling ----------------------------------------------------------

-- Accepts "host", "host:port", or a full "http://host:port/" and returns a
-- clean "host:port", or nil when the text isn't a usable address.
local function normalizeAddress(text)
	if type(text) ~= "string" then
		return nil
	end
	text = (text:gsub("^%s+", ""))
	text = (text:gsub("%s+$", ""))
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

local address = normalizeAddress(plugin:GetSetting("TetherAddress")) or DEFAULT_ADDRESS
local baseUrl = "http://" .. address
local notifyEnabled = plugin:GetSetting("TetherNotify") ~= false

-- State ---------------------------------------------------------------------

local syncing = false
local syncToken = 0
local initialized = false
local serverDown = true
local serverFound = false
local problem = nil -- nil, "refused", or "blocked"
local linkState = nil
local hasBeenOnline = false
local needsResync = false
local lastRetry = 0
local lastHttpError = nil
local pendingScheduled = false
local lastSyncTime = 0
local changesSent = 0
local changesReceived = 0

local connections = {}
local guiConnections = {}
local scriptConnections = {}
local ignoreSource = {}
local pending = {}
local pathToScript = {}
local scriptToPath = {}
local createdFromDisk = setmetatable({}, { __mode = "k" })

local startSync, stopSync

-- Script paths --------------------------------------------------------------

-- Replace characters that cannot appear in a file name.
local function sanitize(name)
	return (name:gsub("[/\\:*?\"<>|]", "_"))
end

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

local function buildBasePath(script)
	local service = getServiceFor(script)
	if not service then
		return nil
	end

	local segments = { sanitize(service.Name) }

	local chain = {}
	local node = script.Parent
	while node and node ~= service do
		table.insert(chain, 1, node)
		node = node.Parent
	end

	for _, ancestor in ipairs(chain) do
		local name = sanitize(ancestor.Name)
		-- GUI ancestors get a "Name (ClassName)" folder; other objects do not.
		if ancestor:IsA("GuiObject") or ancestor:IsA("LayerCollector") then
			name = name .. " (" .. ancestor.ClassName .. ")"
		end
		table.insert(segments, name)
	end

	table.insert(segments, sanitize(script.Name) .. ".lua")
	return table.concat(segments, "/")
end

local function refreshMapping()
	local newPathToScript = {}
	local newScriptToPath = {}

	for _, serviceName in ipairs(SERVICES) do
		local service = game:FindService(serviceName)
		if service then
			for _, instance in ipairs(service:GetDescendants()) do
				if isScript(instance) then
					local basePath = buildBasePath(instance)
					if basePath then
						local path = basePath
						local suffix = 2
						while newPathToScript[path] do
							path = (basePath:gsub("%.lua$", "_" .. suffix .. ".lua"))
							suffix += 1
						end
						newPathToScript[path] = instance
						newScriptToPath[instance] = path
					end
				end
			end
		end
	end

	pathToScript = newPathToScript
	scriptToPath = newScriptToPath
end

local function inferScriptClass(serviceName)
	if serviceName == "StarterGui" or serviceName == "StarterPlayer" or serviceName == "ReplicatedFirst" then
		return "LocalScript"
	end
	if serviceName == "ReplicatedStorage" or serviceName == "ServerStorage" then
		return "ModuleScript"
	end
	return "Script"
end

-- Theme and widgets ---------------------------------------------------------

local palette = {}
local themed = {}
local buttons = {}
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
		card = dark and bg:Lerp(white, 0.05) or bg:Lerp(black, 0.03),
		border = dark and bg:Lerp(white, 0.14) or bg:Lerp(black, 0.12),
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
	corner(item, 8)
	stroke(item)
	addTheme(item, "BackgroundColor3", "card")
	return item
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
	corner(button, 6)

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

-- Window --------------------------------------------------------------------

computePalette()

local widgetInfo = DockWidgetPluginGuiInfo.new(
	Enum.InitialDockState.Float,
	false,
	false,
	340,
	520,
	300,
	480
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

	local content = Instance.new("Frame")
	content.Name = "Content"
	content.BackgroundTransparency = 1
	content.Position = UDim2.fromOffset(PAD, PAD)
	content.Size = UDim2.new(1, -PAD * 2, 1, -PAD * 2)
	content.Parent = root
	listLayout(content, Enum.FillDirection.Vertical, GAP)

	-- Header: title, version, status pill
	do
		local header = Instance.new("Frame")
		header.Name = "Header"
		header.BackgroundTransparency = 1
		header.Size = UDim2.new(1, 0, 0, 40)
		header.LayoutOrder = 1
		header.Parent = content

		local titleGroup = Instance.new("Frame")
		titleGroup.BackgroundTransparency = 1
		titleGroup.AnchorPoint = Vector2.new(0, 0.5)
		titleGroup.Position = UDim2.new(0, 0, 0.5, 0)
		titleGroup.Size = UDim2.fromOffset(0, 28)
		titleGroup.AutomaticSize = Enum.AutomaticSize.X
		titleGroup.Parent = header
		local titleLayout = listLayout(titleGroup, Enum.FillDirection.Horizontal, 8)
		titleLayout.VerticalAlignment = Enum.VerticalAlignment.Center

		local title = makeLabel(titleGroup, "Tether", 22, Enum.Font.BuilderSansBold, "text")
		title.AutomaticSize = Enum.AutomaticSize.XY
		title.LayoutOrder = 1
		local version = makeLabel(titleGroup, "v" .. TETHER_VERSION, 12, nil, "dim")
		version.AutomaticSize = Enum.AutomaticSize.XY
		version.LayoutOrder = 2

		local pill = Instance.new("Frame")
		pill.Name = "StatusPill"
		pill.AnchorPoint = Vector2.new(1, 0.5)
		pill.Position = UDim2.new(1, 0, 0.5, 0)
		pill.Size = UDim2.fromOffset(0, 24)
		pill.AutomaticSize = Enum.AutomaticSize.X
		pill.BorderSizePixel = 0
		pill.BackgroundTransparency = 0.86
		pill.Parent = header
		corner(pill, 12)
		padding(pill, 0, 10, 0, 10)
		local pillLayout = listLayout(pill, Enum.FillDirection.Horizontal, 6)
		pillLayout.VerticalAlignment = Enum.VerticalAlignment.Center

		local pillDot = Instance.new("Frame")
		pillDot.Size = UDim2.fromOffset(8, 8)
		pillDot.BorderSizePixel = 0
		pillDot.LayoutOrder = 1
		pillDot.Parent = pill
		corner(pillDot, 4)

		local pillLabel = makeLabel(pill, "", 13, Enum.Font.BuilderSansMedium, "text")
		pillLabel.AutomaticSize = Enum.AutomaticSize.XY
		pillLabel.LayoutOrder = 2

		ui.pill = pill
		ui.pillDot = pillDot
		ui.pillLabel = pillLabel
	end

	-- Connection card: address, connect button, hint
	do
		local card = makeCard(content)
		card.Name = "Connection"
		card.Size = UDim2.new(1, 0, 0, 136)
		card.LayoutOrder = 2
		padding(card, 12, 12, 12, 12)

		local serverLabel = makeLabel(card, "Server address", 12, Enum.Font.BuilderSansMedium, "dim")
		serverLabel.Size = UDim2.new(1, 0, 0, 14)

		local inputFrame = Instance.new("Frame")
		inputFrame.Position = UDim2.fromOffset(0, 20)
		inputFrame.Size = UDim2.new(1, 0, 0, 30)
		inputFrame.BorderSizePixel = 0
		inputFrame.Parent = card
		corner(inputFrame, 6)
		addTheme(inputFrame, "BackgroundColor3", "bg")
		local inputStroke = stroke(inputFrame)

		local addressBox = Instance.new("TextBox")
		addressBox.BackgroundTransparency = 1
		addressBox.BorderSizePixel = 0
		addressBox.Position = UDim2.fromOffset(10, 0)
		addressBox.Size = UDim2.new(1, -66, 1, 0)
		addressBox.Font = Enum.Font.BuilderSans
		addressBox.TextSize = 14
		addressBox.TextXAlignment = Enum.TextXAlignment.Left
		addressBox.ClearTextOnFocus = false
		addressBox.PlaceholderText = DEFAULT_ADDRESS
		addressBox.Text = address
		addressBox.Parent = inputFrame
		addTheme(addressBox, "TextColor3", "text")
		addTheme(addressBox, "PlaceholderColor3", "dim")

		local resetButton, resetState = makeButton(inputFrame, "Reset", "ghost", 12)
		resetButton.AnchorPoint = Vector2.new(1, 0.5)
		resetButton.Position = UDim2.new(1, -4, 0.5, 0)
		resetButton.Size = UDim2.fromOffset(48, 22)
		resetButton.Visible = address ~= DEFAULT_ADDRESS

		local connectButton, connectState = makeButton(card, "Connect", "primary", 14)
		connectButton.Position = UDim2.fromOffset(0, 58)
		connectButton.Size = UDim2.new(1, 0, 0, 32)

		local hint = makeLabel(card, "", 12, nil, "sub")
		hint.Position = UDim2.fromOffset(0, 98)
		hint.Size = UDim2.new(1, 0, 0, 14)

		ui.inputStroke = inputStroke
		ui.addressBox = addressBox
		ui.resetButton = resetButton
		ui.resetState = resetState
		ui.connectButton = connectButton
		ui.connectState = connectState
		ui.hint = hint
	end

	-- Stats: scripts, sent, received
	do
		local row = Instance.new("Frame")
		row.Name = "Stats"
		row.BackgroundTransparency = 1
		row.Size = UDim2.new(1, 0, 0, 64)
		row.LayoutOrder = 3
		row.Parent = content
		listLayout(row, Enum.FillDirection.Horizontal, 8)

		local function makeStat(order, caption)
			local card = makeCard(row)
			card.Size = UDim2.new(1 / 3, -6, 1, 0)
			card.LayoutOrder = order
			padding(card, 10, 10, 10, 10)

			local value = makeLabel(card, "0", 20, Enum.Font.BuilderSansBold, "text")
			value.Size = UDim2.new(1, 0, 0, 26)

			local captionLabel = makeLabel(card, caption, 12, nil, "dim")
			captionLabel.Position = UDim2.fromOffset(0, 28)
			captionLabel.Size = UDim2.new(1, 0, 0, 14)
			return value
		end

		ui.scriptsValue = makeStat(1, "Scripts")
		ui.sentValue = makeStat(2, "Sent")
		ui.receivedValue = makeStat(3, "Received")
	end

	-- Activity: header, list, empty state
	do
		local card = makeCard(content)
		card.Name = "Activity"
		card.Size = UDim2.new(1, 0, 0, 150)
		card.LayoutOrder = 4
		ui.activityCard = card

		local headerRow = Instance.new("Frame")
		headerRow.BackgroundTransparency = 1
		headerRow.Position = UDim2.fromOffset(12, 8)
		headerRow.Size = UDim2.new(1, -24, 0, 24)
		headerRow.Parent = card

		local activityTitle = makeLabel(headerRow, "Activity", 14, Enum.Font.BuilderSansBold, "text")
		activityTitle.Size = UDim2.new(0.5, 0, 1, 0)

		local actions = Instance.new("Frame")
		actions.BackgroundTransparency = 1
		actions.AnchorPoint = Vector2.new(1, 0)
		actions.Position = UDim2.new(1, 0, 0, 0)
		actions.Size = UDim2.new(0, 0, 1, 0)
		actions.AutomaticSize = Enum.AutomaticSize.X
		actions.Parent = headerRow
		local actionsLayout = listLayout(actions, Enum.FillDirection.Horizontal, 4)
		actionsLayout.VerticalAlignment = Enum.VerticalAlignment.Center

		local notifyButton, notifyState = makeButton(
			actions,
			notifyEnabled and "Alerts on" or "Alerts off",
			"ghost",
			12
		)
		notifyButton.Size = UDim2.fromOffset(70, 22)
		notifyButton.LayoutOrder = 1

		local clearButton = makeButton(actions, "Clear", "ghost", 12)
		clearButton.Size = UDim2.fromOffset(46, 22)
		clearButton.LayoutOrder = 2

		local scroll = Instance.new("ScrollingFrame")
		scroll.Name = "List"
		scroll.BackgroundTransparency = 1
		scroll.BorderSizePixel = 0
		scroll.Position = UDim2.fromOffset(0, 34)
		scroll.Size = UDim2.new(1, 0, 1, -34)
		scroll.ScrollBarThickness = 4
		scroll.CanvasSize = UDim2.new()
		scroll.AutomaticCanvasSize = Enum.AutomaticSize.Y
		scroll.ScrollingDirection = Enum.ScrollingDirection.Y
		scroll.Parent = card
		addTheme(scroll, "ScrollBarImageColor3", "dim")
		padding(scroll, 0, 12, 8, 12)
		listLayout(scroll, Enum.FillDirection.Vertical, 2)

		local empty = makeLabel(card, "Nothing yet. Changes will show up here.", 13, nil, "dim")
		empty.Position = UDim2.fromOffset(0, 34)
		empty.Size = UDim2.new(1, 0, 1, -34)
		empty.TextXAlignment = Enum.TextXAlignment.Center
		empty.TextWrapped = true

		ui.notifyButton = notifyButton
		ui.clearButton = clearButton
		ui.logScroll = scroll
		ui.emptyLabel = empty
	end

	-- Footer: last sync and "Sync all"
	do
		local footer = Instance.new("Frame")
		footer.Name = "Footer"
		footer.BackgroundTransparency = 1
		footer.Size = UDim2.new(1, 0, 0, 28)
		footer.LayoutOrder = 5
		footer.Parent = content

		local lastSync = makeLabel(footer, "", 12, nil, "dim")
		lastSync.Size = UDim2.new(1, -100, 1, 0)

		local syncAllButton, syncAllState = makeButton(footer, "Sync all", "secondary", 13)
		syncAllButton.AnchorPoint = Vector2.new(1, 0.5)
		syncAllButton.Position = UDim2.new(1, 0, 0.5, 0)
		syncAllButton.Size = UDim2.fromOffset(92, 28)

		ui.lastSync = lastSync
		ui.syncAllButton = syncAllButton
		ui.syncAllState = syncAllState
	end

	-- Toast: bottom-right prompt shown when a server is found
	do
		local toast = Instance.new("CanvasGroup")
		toast.Name = "Toast"
		toast.AnchorPoint = Vector2.new(1, 1)
		toast.Position = UDim2.new(1, -PAD, 1, -PAD)
		toast.Size = UDim2.fromOffset(272, 0)
		toast.AutomaticSize = Enum.AutomaticSize.Y
		toast.BorderSizePixel = 0
		toast.GroupTransparency = 1
		toast.Visible = false
		toast.ZIndex = 10
		toast.Parent = root
		corner(toast, 10)
		stroke(toast)
		addTheme(toast, "BackgroundColor3", "card")
		padding(toast, 14, 14, 14, 14)
		listLayout(toast, Enum.FillDirection.Vertical, 10)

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
		buttonRow.Size = UDim2.new(1, 0, 0, 32)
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

	-- Let the activity card use whatever height is left over.
	local function relayout()
		local available = content.AbsoluteSize.Y - FIXED_HEIGHT
		ui.activityCard.Size = UDim2.new(1, 0, 0, math.max(120, available))
	end
	relayout()
	connectGui(content:GetPropertyChangedSignal("AbsoluteSize"), relayout)
end

buildUi()

-- Activity feed and status ---------------------------------------------------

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

local function escapeRich(text)
	return (tostring(text):gsub("&", "&amp;"):gsub("<", "&lt;"):gsub(">", "&gt;"))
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
	local text = string.format("<b>%s</b>", escapeRich(entry.label))
	if entry.detail and entry.detail ~= "" then
		text ..= string.format(
			'  <font color="#%s">%s</font>',
			palette.sub:ToHex(),
			escapeRich(entry.detail)
		)
	end
	entry.text.Text = text
	entry.text.TextColor3 = entry.kind == "error" and palette.red or palette.text
	entry.time.TextColor3 = palette.dim
end

local function addLog(kind, label, detail)
	logId += 1

	local row = Instance.new("Frame")
	row.Name = "Row"
	row.BackgroundTransparency = 1
	row.Size = UDim2.new(1, 0, 0, 24)
	row.LayoutOrder = -logId

	local dot = Instance.new("Frame")
	dot.AnchorPoint = Vector2.new(0, 0.5)
	dot.Position = UDim2.new(0, 2, 0.5, 0)
	dot.Size = UDim2.fromOffset(6, 6)
	dot.BorderSizePixel = 0
	dot.Parent = row
	corner(dot, 3)

	local text = Instance.new("TextLabel")
	text.BackgroundTransparency = 1
	text.Position = UDim2.fromOffset(16, 0)
	text.Size = UDim2.new(1, -64, 1, 0)
	text.Font = Enum.Font.BuilderSans
	text.TextSize = 13
	text.RichText = true
	text.TextXAlignment = Enum.TextXAlignment.Left
	text.TextTruncate = Enum.TextTruncate.AtEnd
	text.Parent = row

	local time = Instance.new("TextLabel")
	time.BackgroundTransparency = 1
	time.AnchorPoint = Vector2.new(1, 0)
	time.Position = UDim2.new(1, 0, 0, 0)
	time.Size = UDim2.new(0, 44, 1, 0)
	time.Font = Enum.Font.BuilderSans
	time.TextSize = 12
	time.TextXAlignment = Enum.TextXAlignment.Right
	time.Parent = row

	local entry = {
		row = row,
		dot = dot,
		text = text,
		time = time,
		kind = kind,
		label = label,
		detail = detail,
		stamp = os.time(),
	}
	table.insert(logRows, entry)
	renderRow(entry)
	time.Text = formatAgo(entry.stamp)
	row.Parent = ui.logScroll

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

local function trackedCount()
	local count = 0
	for script in pairs(scriptToPath) do
		if script.Parent then
			count += 1
		end
	end
	return count
end

local function updateGui()
	if not widget.Enabled then
		return
	end

	local label, color, hint
	if problem == "refused" then
		label, color, hint = "Can't connect", palette.red, "Tether didn't accept this plugin."
	elseif problem == "blocked" then
		label, color, hint = "Can't connect", palette.red, "Studio blocked the request. Allow it when asked."
	elseif syncing and serverDown then
		label, color, hint = "Connecting", palette.amber, "Waiting for Tether to start."
	elseif syncing then
		label, color, hint = "Connected", palette.green, "Syncing with " .. address
	elseif serverFound then
		label, color, hint = "Ready", palette.accent, "Tether is running."
	else
		label, color, hint = "Not connected", palette.dim, "Waiting for Tether to start."
	end

	ui.pill.BackgroundColor3 = color
	ui.pillDot.BackgroundColor3 = color
	ui.pillLabel.Text = label
	ui.pillLabel.TextColor3 = color
	ui.hint.Text = hint
	ui.hint.TextColor3 = problem and palette.red or palette.sub

	ui.connectButton.Text = syncing and "Disconnect" or "Connect"
	setButtonState(ui.connectState, syncing and "secondary" or "primary", false)
	setButtonState(ui.syncAllState, "secondary", not (syncing and initialized and not serverDown))
	ui.resetButton.Visible = address ~= DEFAULT_ADDRESS

	ui.scriptsValue.Text = tostring(trackedCount())
	ui.sentValue.Text = tostring(changesSent)
	ui.receivedValue.Text = tostring(changesReceived)

	if lastSyncTime == 0 then
		ui.lastSync.Text = "No syncs yet"
	else
		local ago = formatAgo(lastSyncTime)
		ui.lastSync.Text = "Last sync " .. (ago == "now" and "just now" or (ago .. " ago"))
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
	for _, entry in ipairs(logRows) do
		renderRow(entry)
	end
	updateGui()
end

-- Toast ---------------------------------------------------------------------

local toastShown = false

local function showToast(message)
	local toast = ui.toast
	ui.toastMessage.Text = message
	toast.Visible = true
	toast.Position = UDim2.new(1, -PAD, 1, -PAD + 16)
	toast.GroupTransparency = 1
	toastShown = true
	TweenService:Create(
		toast,
		TweenInfo.new(0.25, Enum.EasingStyle.Quad, Enum.EasingDirection.Out),
		{ Position = UDim2.new(1, -PAD, 1, -PAD), GroupTransparency = 0 }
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
		{ Position = UDim2.new(1, -PAD, 1, -PAD + 16), GroupTransparency = 1 }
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
	showToast("Tether is running at " .. address .. ". Connect and start syncing?")
end

-- Talking to the server -----------------------------------------------------

local function request(method, path, body)
	local ok, response = pcall(function()
		local headers = { ["X-Tether-Token"] = TETHER_TOKEN }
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
		return nil, message, status
	end

	local decodedOk, decoded = pcall(function()
		return HttpService:JSONDecode(response.Body)
	end)
	if not decodedOk then
		return nil, "The server sent invalid JSON.", status
	end

	return decoded, nil, status
end

-- Sorts a failed request into "refused", "blocked", "offline", or "error".
local function classify(err, status)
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
	else
		serverDown = true
		if initialized then
			needsResync = true
		end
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
	setLink("online")
end

local function handleRequestError(err, status)
	debugLog(err)
	local kind = classify(err, status)
	if kind == "error" then
		-- The server answered, but this one request failed.
		if lastHttpError ~= status then
			lastHttpError = status
			addLog("error", "Couldn't sync a script")
		end
	else
		setLink(kind)
	end
end

-- Syncing scripts -----------------------------------------------------------

local connectScript
local sendScript
local queueSend
local createFromPath
local applyContent

function connectScript(script)
	if scriptConnections[script] then
		return
	end

	local changed = script.Changed:Connect(function(property)
		if property == "Source" then
			if not syncing then
				return
			end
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
			if syncing then
				refreshMapping()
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
		scriptConnections[script] = nil
		scriptToPath[script] = nil
		pending[script] = nil
		for path, value in pairs(pathToScript) do
			if value == script then
				pathToScript[path] = nil
			end
		end
	end)

	scriptConnections[script] = {
		changed = changed,
		destroying = destroying,
	}
end

function sendScript(script)
	if not syncing or not script.Parent then
		return false
	end

	local path = scriptToPath[script]
	if not path then
		refreshMapping()
		path = scriptToPath[script]
	end
	if not path then
		return false
	end

	local result, err, status = request("POST", "/studio-change", {
		path = path,
		content = script.Source,
	})
	if not result then
		handleRequestError(err, status)
		return false
	end

	markOnline()
	changesSent += 1
	lastSyncTime = os.time()
	addLog("sent", "Sent", path)
	return true
end

function queueSend(script)
	pending[script] = true
	if pendingScheduled then
		return
	end
	pendingScheduled = true

	-- Wait 0.5 seconds so a burst of typing becomes one send.
	task.delay(0.5, function()
		pendingScheduled = false
		if not syncing then
			pending = {}
			return
		end
		local batch = pending
		pending = {}
		for item in pairs(batch) do
			if item.Parent then
				sendScript(item)
			end
		end
	end)
end

function applyContent(script, content)
	-- Cancel any queued Studio -> disk send for this script; disk just won.
	pending[script] = nil
	if script.Source == content then
		return false
	end
	ignoreSource[script] = content
	script.Source = content
	return true
end

local function splitPath(path)
	local parts = {}
	for part in string.gmatch(path, "[^/]+") do
		table.insert(parts, part)
	end
	return parts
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
		local name, className = string.match(segment, "^(.-) %(([%w_]+)%)$")

		if className and name ~= "" then
			local child = current:FindFirstChild(name)
			if not child then
				local ok, instance = pcall(Instance.new, className)
				if not ok then
					return nil
				end
				instance.Name = name
				instance.Parent = current
				child = instance
			end
			current = child
		else
			local child = current:FindFirstChild(segment)
			if not child then
				child = Instance.new("Folder")
				child.Name = segment
				child.Parent = current
			end
			current = child
		end
	end

	local fileName = segments[#segments]
	local scriptName = string.match(fileName, "^(.+)%.lua$")
	if not scriptName then
		return nil
	end

	local existing = current:FindFirstChild(scriptName)
	if existing and isScript(existing) then
		applyContent(existing, content)
		return existing
	end

	local ok, newScript = pcall(Instance.new, inferScriptClass(serviceName))
	if not ok then
		return nil
	end

	-- Marked before parenting so the "script added" handler won't send it back.
	createdFromDisk[newScript] = true
	local setOk = pcall(function()
		newScript.Name = scriptName
		newScript.Source = content
		newScript.Parent = current
	end)
	if not setOk then
		createdFromDisk[newScript] = nil
		return nil
	end

	connectScript(newScript)
	pathToScript[path] = newScript
	scriptToPath[newScript] = path
	return newScript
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
				if createdFromDisk[instance] then
					createdFromDisk[instance] = nil
					return
				end
				queueSend(instance)
			end))
		end
	end
end

local function sendAll()
	refreshMapping()
	local count = 0

	for script, path in pairs(scriptToPath) do
		if script.Parent then
			local result, err, status = request("POST", "/studio-change", {
				path = path,
				content = script.Source,
			})
			if not result then
				handleRequestError(err, status)
				return false
			end
			count += 1
			changesSent += 1
			lastSyncTime = os.time()
		end
	end

	markOnline()
	if count > 0 then
		addLog("sent", "Sent", count .. (count == 1 and " script" or " scripts"))
	end
	return true
end

local function pullMissing()
	refreshMapping()

	local files, err, status = request("GET", "/files")
	if not files then
		handleRequestError(err, status)
		return false
	end
	if type(files) ~= "table" then
		return false
	end

	markOnline()
	local created = 0
	for _, file in ipairs(files) do
		if type(file) == "table"
			and type(file.path) == "string"
			and type(file.content) == "string"
			and not pathToScript[file.path]
		then
			if createFromPath(file.path, file.content) then
				created += 1
			end
		end
	end

	if created > 0 then
		changesReceived += created
		lastSyncTime = os.time()
		addLog("received", "Received", created .. (created == 1 and " script" or " scripts"))
	end
	return true
end

local function initializeSync()
	refreshMapping()
	connectExistingScripts()

	if not pullMissing() then
		return false
	end
	if not sendAll() then
		return false
	end

	initialized = true
	return true
end

local function applyChanges()
	local changes, err, status = request("GET", "/changes")
	if not changes then
		handleRequestError(err, status)
		return false
	end
	if type(changes) ~= "table" then
		return false
	end

	markOnline()
	for _, change in ipairs(changes) do
		if type(change) == "table"
			and type(change.path) == "string"
			and type(change.content) == "string"
		then
			local target = pathToScript[change.path]
			if not target then
				refreshMapping()
				target = pathToScript[change.path]
			end

			if target and target.Parent then
				if applyContent(target, change.content) then
					changesReceived += 1
					lastSyncTime = os.time()
					addLog("received", "Received", change.path)
				end
			else
				local created = createFromPath(change.path, change.content)
				if created then
					changesReceived += 1
					lastSyncTime = os.time()
					addLog("received", "Received", change.path)
				end
			end
		end
	end
	return true
end

local function syncLoop(token)
	while syncing and token == syncToken do
		local now = os.time()
		if serverDown and now - lastRetry < 5 then
			task.wait(1)
		else
			lastRetry = now
			if not initialized then
				initializeSync()
			elseif applyChanges() and needsResync then
				-- Back online after a gap: send anything changed meanwhile.
				needsResync = false
				sendAll()
			end
			task.wait(1)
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
	needsResync = false
	lastHttpError = nil
	lastRetry = 0
	pending = {}
	pendingScheduled = false
	ignoreSource = {}

	hideToast()
	connectServices()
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

	pending = {}
	pendingScheduled = false
	ignoreSource = {}
	initialized = false
	linkState = nil
	problem = nil
	updateGui()
end

-- Address changes -----------------------------------------------------------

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
	hideToast()

	if syncing then
		stopSync()
		startSync()
	end
	updateGui()
end

-- Wiring --------------------------------------------------------------------

connectGui(studio.ThemeChanged, applyTheme)

connectGui(ui.connectButton.MouseButton1Click, function()
	if syncing then
		stopSync()
	else
		startSync()
	end
	plugin:SetSetting("TetherSyncing", syncing)
end)

connectGui(ui.syncAllButton.MouseButton1Click, function()
	if ui.syncAllState.disabled then
		return
	end
	task.spawn(sendAll)
end)

connectGui(ui.clearButton.MouseButton1Click, clearLog)

connectGui(ui.notifyButton.MouseButton1Click, function()
	notifyEnabled = not notifyEnabled
	plugin:SetSetting("TetherNotify", notifyEnabled)
	ui.notifyButton.Text = notifyEnabled and "Alerts on" or "Alerts off"
	if not notifyEnabled then
		hideToast()
	end
end)

connectGui(ui.resetButton.MouseButton1Click, function()
	applyAddress(DEFAULT_ADDRESS)
end)

connectGui(ui.addressBox.Focused, function()
	ui.inputStroke.Color = palette.accent
end)

connectGui(ui.addressBox.FocusLost, function()
	ui.inputStroke.Color = palette.border
	applyAddress(ui.addressBox.Text)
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
				if not serverFound then
					serverFound = true
					promptConnect()
				end
			else
				local kind = classify(err, status)
				serverFound = false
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
updateGui()

if plugin:GetSetting("TetherSyncing") == true then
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