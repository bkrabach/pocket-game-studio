extends Node
## On-demand engine viewport evidence. A rendered image is not physical-panel
## proof. No request schedules drawing, changes pause, or wakes a display.
const MAX_PIXELS := 4*1024*1024
const MAX_TIMEOUT_MS := 5000
class PngWork extends RefCounted:
	var image: Image
	var path := ""
	var deadline_usec := 0
	var deadline_wall_ns := 0
	var mutex := Mutex.new()
	var cancelled := false
	var result := ERR_BUSY
	func expired() -> bool:
		return Time.get_ticks_usec() >= deadline_usec or int(Time.get_unix_time_from_system()*1e9) >= deadline_wall_ns
	func cancel() -> void:
		mutex.lock()
		cancelled = true
		mutex.unlock()
	func run() -> void:
		mutex.lock()
		var skip := cancelled or expired()
		mutex.unlock()
		if skip:
			result = ERR_TIMEOUT
			return
		var temporary := path+".part"
		var saved := image.save_png(temporary)
		mutex.lock()
		if saved == OK and not cancelled and not expired():
			result = DirAccess.rename_absolute(temporary,path)
		else:
			result = ERR_TIMEOUT if cancelled or expired() else saved
		mutex.unlock()
		if FileAccess.file_exists(temporary): DirAccess.remove_absolute(temporary)

var game: Node
var reply: Callable
var capture_root := ""
var identities := {}
var available := false
var availability_error := "Capture is not configured"
var pending := {}
var work: PngWork
var task := -1
var frame_sequence := 0
var uuid_pattern := RegEx.new()
var completed := {}

func _ready() -> void:
	process_mode = Node.PROCESS_MODE_ALWAYS
	capture_root = OS.get_environment("GAME_CAPTURE_ROOT")
	identities = {"generation":OS.get_environment("GAME_HOST_GENERATION"),
		"session_id":OS.get_environment("GAME_CAPTURE_SESSION_ID"),
		"project_id":OS.get_environment("GAME_CAPTURE_PROJECT_ID"),
		"build_id":OS.get_environment("GAME_CAPTURE_BUILD_ID"),
		"save_id":OS.get_environment("GAME_CAPTURE_SAVE_ID")}
	uuid_pattern.compile("^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
	if not capture_root.is_absolute_path(): return
	for value: String in identities.values():
		if value.is_empty(): return
	if DisplayServer.get_name()=="headless":
		availability_error = "Headless simulation has no rendered viewport"
		return
	if DirAccess.make_dir_recursive_absolute(capture_root) != OK:
		availability_error = "Could not prepare the configured capture directory"
		return
	available = true
	availability_error = ""
	RenderingServer.frame_post_draw.connect(frame_drawn)

func envelope(capture_id: String, ok: bool, error := "") -> Dictionary:
	var value := identities.duplicate()
	value.merge({"protocol":1,"capture_id":capture_id,"ok":ok,"error":error,
		"source":"engine_viewport","physical_panel_verified":false})
	return value

func emit_receipt(receipt: Dictionary) -> void:
	if reply.is_valid(): reply.call({"host_capture":receipt})

func valid_identity(command: Dictionary) -> bool:
	for key: String in identities:
		if command.get(key) != identities[key]: return false
	return true

func accept(command: Dictionary) -> void:
	var id: Variant = command.get("capture_id","")
	if not id is String or uuid_pattern.search(id)==null or command.get("token") != id:
		return
	if not valid_identity(command):
		emit_receipt(envelope(id,false,"Capture identity does not match this game launch"))
		return
	if command.get("command")=="host_capture_cancel":
		if not pending.is_empty() and pending.capture_id==id:
			finish_failure("Capture cancelled")
		return
	if command.get("command")!="host_capture": return
	if completed.has(id):
		# Idempotent retries retain the actual frame timestamp, not a fresh claim.
		emit_receipt(completed[id])
		return
	if not pending.is_empty():
		if pending.capture_id != id: emit_receipt(envelope(id,false,"Another viewport capture is pending"))
		return
	if work != null:
		emit_receipt(envelope(id,false,"Previous capture work is still retiring"))
		return
	if not available:
		emit_receipt(envelope(id,false,availability_error))
		return
	var timeout: Variant = command.get("timeout_ms")
	var wall_deadline: Variant = command.get("deadline_wall_ns")
	if (not (timeout is int or timeout is float) or not is_finite(float(timeout))
			or float(timeout)<=0 or float(timeout)>MAX_TIMEOUT_MS
			or not (wall_deadline is int or wall_deadline is float) or not is_finite(float(wall_deadline))):
		emit_receipt(envelope(id,false,"Invalid capture deadline"))
		return
	var now_wall := int(Time.get_unix_time_from_system()*1e9)
	if int(wall_deadline)<=now_wall:
		emit_receipt(envelope(id,false,"Capture deadline expired"))
		return
	var path := capture_root.path_join(id.to_lower()+".png")
	if FileAccess.file_exists(path) or FileAccess.file_exists(path+".part"):
		emit_receipt(envelope(id,false,"Capture ID already has retained evidence"))
		return
	pending = {"capture_id":id,"path":path,"deadline_usec":Time.get_ticks_usec()+int(float(timeout)*1000),
		"deadline_wall_ns":int(wall_deadline)}

func expired() -> bool:
	return not pending.is_empty() and (Time.get_ticks_usec() >= int(pending.deadline_usec)
		or int(Time.get_unix_time_from_system()*1e9) >= int(pending.deadline_wall_ns))

func finish_failure(error: String) -> void:
	if pending.is_empty(): return
	if work != null: work.cancel()
	# A worker may have atomically published just before cancellation. Its
	# receipt is still pending, so retire that file before reporting failure.
	if FileAccess.file_exists(pending.path): DirAccess.remove_absolute(pending.path)
	var receipt := envelope(pending.capture_id,false,error)
	remember(receipt)
	pending.clear()
	emit_receipt(receipt)

func remember(receipt: Dictionary) -> void:
	completed[receipt.capture_id] = receipt
	while completed.size()>32: completed.erase(completed.keys()[0])

func frame_drawn() -> void:
	frame_sequence += 1
	if pending.is_empty() or work != null: return
	if expired():
		finish_failure("Capture deadline expired before a rendered frame")
		return
	var viewport := game.get_viewport() if game else get_viewport()
	var size := Vector2i(viewport.get_visible_rect().size)
	if size.x<=0 or size.y<=0 or size.x>4096 or size.y>4096 or size.x*size.y>MAX_PIXELS:
		finish_failure("Viewport dimensions exceed the capture budget")
		return
	var ticks := Time.get_ticks_usec()
	var wall_ns := int(Time.get_unix_time_from_system()*1e9)
	var actual_state: Dictionary = game.capture_state() if game and game.has_method("capture_state") else {}
	var image := viewport.get_texture().get_image()
	if image==null or image.is_empty() or image.get_width()>4096 or image.get_height()>4096 or image.get_width()*image.get_height()>MAX_PIXELS:
		finish_failure("Viewport readback returned no bounded image")
		return
	if expired():
		finish_failure("Viewport readback exceeded the capture deadline")
		return
	var receipt := envelope(pending.capture_id,true)
	receipt.merge({"path":pending.path,"width":image.get_width(),"height":image.get_height(),
		"frame_sequence":frame_sequence,"captured_ticks_usec":ticks,"captured_wall_ns":wall_ns,"state":actual_state})
	pending["receipt"] = receipt
	work = PngWork.new()
	work.image = image
	work.path = pending.path
	work.deadline_usec = pending.deadline_usec
	work.deadline_wall_ns = pending.deadline_wall_ns
	task = WorkerThreadPool.add_task(work.run,false,"Game viewport evidence PNG")

func _process(_dt: float) -> void:
	if expired(): finish_failure("Capture deadline expired")
	if work == null or task<0 or not WorkerThreadPool.is_task_completed(task): return
	WorkerThreadPool.wait_for_task_completion(task)
	task = -1
	var result := work.result
	work = null
	if pending.is_empty(): return
	if expired():
		finish_failure("Capture deadline expired before completion")
	elif result != OK:
		finish_failure("Could not complete viewport PNG: "+str(result))
	else:
		var receipt: Dictionary = pending.receipt
		remember(receipt)
		pending.clear()
		emit_receipt(receipt)

func _exit_tree() -> void:
	if RenderingServer.frame_post_draw.is_connected(frame_drawn):
		RenderingServer.frame_post_draw.disconnect(frame_drawn)
	if work != null:
		work.cancel()
		# Shutdown only; ordinary frames poll completion without blocking. The
		# supervisor still owns the process watchdog if local filesystem I/O stalls.
		if task>=0: WorkerThreadPool.wait_for_task_completion(task)
	if not pending.is_empty():
		if FileAccess.file_exists(pending.path): DirAccess.remove_absolute(pending.path)
