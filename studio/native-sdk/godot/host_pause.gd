extends Node
## Logical engine pause surrounds the supervisor's OS freeze. The always-live
## host node consumes resumed catch-up ticks while the game stays tree-paused.
## Only a deferred commit from an idle/process callback restores the game.
var game: Node
var generation := ""
var port := -1
var acknowledge: Callable
var capture_command: Callable
var socket := PacketPeerUDP.new()
var enabled := false
var phase := "disabled"
var token := ""
var prior_tree_pause := false
var pending_resume := false
var commit_queued := false
var completed: Array[String] = []
var error := ""

func _ready() -> void:
	process_mode = Node.PROCESS_MODE_ALWAYS
	if generation.is_empty(): generation = OS.get_environment("GAME_HOST_GENERATION")
	if port < 0 and not OS.get_environment("GAME_HOST_CONTROL_PORT").is_empty():
		port = OS.get_environment("GAME_HOST_CONTROL_PORT").to_int()
	if generation.is_empty() or port < 0 or port > 65535:
		set_process(false)
		return
	var result := socket.bind(port,"127.0.0.1")
	if result != OK:
		error = "Host control bind failed: "+str(result)
		set_process(false)
		return
	port = socket.get_local_port()
	enabled = true
	phase = "ready"
	emit_ack()

func status() -> Dictionary:
	return {"supported":enabled,"generation":generation,"token":token,"phase":phase,
		"tree_paused":get_tree().paused if is_inside_tree() else false,
		"physics_frame":Engine.get_physics_frames(),"process_frame":Engine.get_process_frames(),"error":error}

func emit_ack() -> void:
	if acknowledge.is_valid(): acknowledge.call({"host_control":status()})

func clear_inputs() -> void:
	if game and game.has_method("clear_host_inputs"):
		game.clear_host_inputs()

func accept(command: Dictionary) -> void:
	if not enabled or command.get("generation") != generation: return
	var request: Variant = command.get("token")
	if not request is String or request.is_empty() or request.length() > 128: return
	match command.get("command",""):
		"host_capture", "host_capture_cancel":
			if capture_command.is_valid(): capture_command.call(command)
		"host_pause":
			if request in completed:
				# A late duplicate must not freeze a resumed generation again.
				if request == token: emit_ack()
				return
			if phase in ["paused","resuming"]:
				if request != token:
					# A display-idle pause may supersede an asynchronous resume.
					# Retain the original tree state, never capture our own pause.
					remember_token(token)
					token = request
					pending_resume = false
					commit_queued = false
					phase = "paused"
					clear_inputs()
				emit_ack()
				return
			token = request
			prior_tree_pause = get_tree().paused
			if game and game.has_method("host_pause_started"):
				game.host_pause_started()
			get_tree().paused = true
			clear_inputs()
			phase = "paused"
			emit_ack()
		"host_resume":
			if request != token: return
			if phase == "resumed":
				emit_ack()
			elif phase == "paused":
				pending_resume = true
				phase = "resuming"

func _process(_dt: float) -> void:
	# No unbounded drain, even if a broken local client floods the UDP port.
	for ignored in 64:
		if socket.get_available_packet_count() == 0: break
		var packet := socket.get_packet()
		if packet.size() > 4096: continue
		var message: Variant = JSON.parse_string(packet.get_string_from_utf8())
		if message is Dictionary: accept(message)
	if phase in ["paused","resuming"]: clear_inputs()
	if pending_resume and not commit_queued:
		commit_queued = true
		# Scheduling from _physics_process could flush between catch-up ticks.
		# Here every game process callback in this recovered frame stays paused.
		resume_at_idle_end.call_deferred(token)

func resume_at_idle_end(expected_token: String) -> void:
	if expected_token != token: return
	commit_queued = false
	if not pending_resume or phase != "resuming": return
	pending_resume = false
	clear_inputs()
	if game and game.has_method("host_resume_completed"):
		game.host_resume_completed()
	get_tree().paused = prior_tree_pause
	phase = "resumed"
	remember_token(token)
	emit_ack()

func remember_token(value: String) -> void:
	completed.append(value)
	if completed.size() > 64: completed.pop_front()

func _exit_tree() -> void:
	if phase in ["paused","resuming"]:
		get_tree().paused = prior_tree_pause
	socket.close()
