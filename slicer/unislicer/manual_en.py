"""The English chapters of the user guide (``unislicer.manual`` builds the guide; same markup:
{t:key} = the interface's name, {k:id} = a shortcut's keys, {img:file|caption} = a picture).
Keep them in step with the Hebrew chapters: the tests check both name every menu command."""

CHAPTERS = (
    ("intro", "Welcome to UniSlicer", """
<p>UniSlicer prepares 3D models for printing: you open the files, arrange them on the plate, add supports
and a raft, slice them into layers and send them to the printer. It is made especially for dental labs -
temporary crowns and bridges, models, gingiva masks, splints and surgical guides.</p>
{img:main.png|The main window: the toolbar on top, the models and their placement on the left, the 3D view in the middle and the settings on the right}
<h3>The usual way of working</h3>
<ol>
<li>Choose the printer, material and quality in the settings panel on the right.</li>
<li>Open the files ({t:open}, {k:open}) or drag them into the window.</li>
<li>Click {t:ocp_button} - every model is recognised, the plate is arranged and supported, and a summary
follows.</li>
<li>Check, and correct by hand where needed (supports, position, orientation).</li>
<li>Click {t:slice} ({k:slice}), then {t:export_print} ({k:export}) or send it to a network printer.</li>
</ol>
"""),
    ("install", "Installing and updating", """
<p>The installer is at:<br><code>https://github.com/bennyzakala/Win11SysCheck/releases/download/unislicer-latest/UniSlicer-Setup.exe</code></p>
<p>When a new version is out, an {t:upd_available} button appears in the status bar at the bottom of the window. Clicking it
downloads the version, checks that the file is whole and genuine (SHA-256) and installs it. You can also check
by hand: {t:more} → {t:more_g_help} → {t:upd_check_now}. {t:upd_check_start} checks at every start. PreForm Server (for Send to Formlabs) is only updated to the version checked and approved for UniSlicer: when this computer has an older one, UniSlicer offers the update (once a day), or by hand: {t:more} → {t:pfs_menu}. If it fails, the current one stays.</p>
<p>If the program once closed suddenly during preparation of a heavy plate, on the next start it switches by
itself to a stable mode that runs the processing on fewer cores (less memory load). To restore full speed:
{t:more} → {t:more_g_settings} → {t:safe_mode_menu}. A new project ({t:new_project}) also restores full speed.</p>
<p>The version number (for example 1.0.215) is shown in the update window and in the job report. Every change
to the program gets a new number.</p>
"""),
    ("screen", "The main window", """
<h3>The top bar</h3>
<ul>
<li>{t:open} - open files.</li>
<li>{t:quick_actions} - {t:ocp_button} and {t:auto_prepare} (the plate in one click, chapter 10) and {t:duplicate}.</li>
<li>{t:arrange} - arranging on the plate; its arrow opens {t:auto_layout}, {t:lay_fill} and {t:align_menu}.</li>
<li>{t:delete}, {t:undo} and {t:redo}.</li>
<li>{t:more} - new, open and save project, and every other command in six groups: {t:more_g_export}, {t:more_g_printers}, {t:shapes} (ready-made shapes, {t:add_text} and {t:void_title}), {t:more_g_model}, {t:more_g_settings} and {t:more_g_help}.</li>
<li>In the middle: switching between {t:prepare} and {t:preview} (the layers after slicing).</li>
<li>On the right: {t:assistant}, {t:theme} (light / dark / your lab's logo) and the language (עברית, English,
Русский, العربية).</li>
</ul>
<h3>The menu bar</h3>
<ul>
<li>{t:menu_file}: {t:new_project} ({k:new_project}), {t:open}, {t:open_project}, {t:recent_files}, {t:save_project}, {t:slice}, {t:export_print},
{t:export_as}, {t:export_stl}, {t:report_save}, the print library, {t:net_title}, {t:queue_title}, {t:fleet_title} and {t:menu_exit}.</li>
<li>{t:menu_edit}: {t:undo}, {t:redo}, {t:select_all}, {t:duplicate}, {t:multiply}, {t:delete}, arranging and
aligning, {t:center}, {t:move_to}, {t:scale_to}, {t:rename}, {t:model_settings}, {t:assemble_models}, {t:merge_models}, {t:hide_models}
and {t:show_all_models}.</li>
<li>{t:menu_info}: {t:assistant}, {t:estimate_title}, {t:manual_menu} ({k:manual}), {t:menu_shortcuts},
{t:menu_updates}, {t:menu_perf_log} and {t:menu_about}.</li>
</ul>
<p>{t:menu_perf_log}: every time the window does not answer for more than 0.2 s, the program writes a line - when, how
long, which part of the program it was in and what was pressed before, with the number of models and the memory. The
log holds no file, model or patient names. The command opens its folder: send performance.jsonl to support when work
gets stuck.</p>
<h3>The left panel</h3>
<p>The {t:objects} list (pick several with Ctrl or Shift) and below it {t:transform}: position, rotation, scale
and size in mm, the {t:rotate_90} buttons, {t:auto_orient}, {t:lay_flat}, {t:center} and {t:reset_transform}.
For resin there is also the {t:supports_card} card. {k:panel_left} hides and shows the panel.</p>
<h3>The 3D view</h3>
<p>Along the side of the view is the toolbar: Move ({k:tool_move}), Rotate ({k:tool_rotate}), Face to plate
({k:tool_face}), Drain hole ({k:tool_hole}), Support keep-out ({k:tool_keepout}), Label ({k:tool_label}) and
Measure ({k:tool_measure}). On top: {t:view_iso}, {t:view_top}, {t:view_front}, {t:view_side} and {t:view_fit}
(click Top, Front or Side again to see the opposite side),
plus {t:overhangs}, showing surfaces without supports, and the section view. The cube in the corner turns the
view when you click one of its faces.</p>
<h3>The settings panel</h3>
<p>At the top you pick the printer family: RESIN (LCD / DLP / SLA) or UV (PolyJet). Below:
the {t:printer} and its plate, the {t:material}, the {t:quality} and Stable / Fast mode, then a settings search
box, a switch between the simple and the full view, and every setting by topic. {t:model_settings} (in the
{t:menu_edit} menu) gives one model settings of its own. A setting you changed gets a reset button, and
hovering over a name explains it. {k:panel_right} hides and shows the panel. At the bottom: {t:slice},
{t:export_print} and sending to a network printer.</p>
"""),
    ("files", "Opening files and the model type", """
<p>Formats: STL, OBJ, 3MF, PLY, AMF, and a ZIP file with models inside. Open them with {t:open} ({k:open}), by
dragging them into the window, or from {t:more} → {t:recent_files}.</p>
<p>When you open files, the {t:ap_title} window lets you choose each file's type (crown / bridge,
model, splint and more). The type is suggested from the file name: a lab code with a tooth range (such as
FYQ-SOD…-16-16-1) is a crown or bridge, <code>_Antag</code> is an antagonist, <code>_Tooth_14</code> is a die,
<code>_Tissue</code> is a gingiva mask. When the name says nothing, the shape decides. You can turn the window
off with {t:more} → {t:more_g_settings} → {t:ap_show_menu}.</p>
<h3>What happens by itself when a file loads</h3>
<ul>
<li><b>{t:open_up_menu}</b> - crowns and bridges are turned so the opening faces up (the inside never touches
a support).</li>
<li><b>{t:tissue_up_menu}</b> - gingiva masks are laid with the flat side up. The same as the <b>{t:tissue_up_btn}</b> tile among the (resin) settings tiles: a click turns it on or off.</li>
<li><b>{t:auto_close_holes}</b> - small holes in the mesh are closed. A crown whose margin was left unjoined is
mended so the crown's opening stays open.</li>
<li>Every other model keeps the orientation it came with in the file.</li>
</ul>
<p>These three are in {t:more} → {t:more_g_settings} and each can be turned off. Red lines on a model mark an open or broken
mesh ({t:show_defects}); {t:repair_mesh} and {t:repair_advanced} mend it.</p>
"""),
    ("printer", "Printer, material and quality", """
<p>Choose the {t:printer} from the list (grouped by maker; a star marks favourites). The plate in the view, the
file format and the exposure settings follow the printer. The full list of printers is in appendix D.</p>
<p>Under {t:material}, the resins tested on this printer come first, with ★. For resins with a maker's table
(Phrozen DS, for instance) choose {s:exposure_mode}: <b>Stable</b> or <b>Fast</b>, and the
exposure and motion come from the table for the printer and the layer height.</p>
<p>Under {t:quality} you choose the layer height. Every setting you change is kept; you can save the combination
as your own profile ({t:save_printer} / {t:save_material}).</p>
<p><b>Stratasys (PolyJet):</b> the send button is {t:gc_btn} instead: each model opens in GrabCAD Print as its own file, with
no slicing first. The shade does not pass in the file, so the window lists the shade to pick there, in Model Settings, for each
model. GrabCAD lays the models out on the tray by itself, and UniSlicer sends nothing to the printer. The base and teeth of one
denture, loaded together, become one model exactly as designed.</p>
<p><b>Formlabs:</b> Formlabs printers print only jobs PreForm prepared. Choose the printer and the resin (such as
Grey V5 or White V5), arrange in UniSlicer, and send with {t:more} → {t:more_g_printers} → {t:fl_menu} (chapter 12).</p>
"""),
    ("place", "Position, orientation and layout", """
<p><b>Moving:</b> drag a model on the plate, or type a position in the left panel. Height above the plate (Z)
lifts the model.</p>
<p><b>Turning:</b> the Rotate tool ({k:tool_rotate}) shows three rings; drag a ring to turn about its axis
(Shift - in 15° steps), with the angle shown next to the cursor. You can also type angles, click
{t:rotate_90}, or use {t:lay_flat} and the Face tool ({k:tool_face}) - click a face and it is laid on the plate.</p>
<p>{t:auto_orient} looks for the orientation that needs the fewest supports; for resin it prefers a tilt, so no
large surface lies parallel to the screen. Right-clicking a model opens a menu with ready orientations, mirror,
direct print on the plate and more.</p>
<h3>Arranging the plate</h3>
<ul>
<li>{t:layout_quick} ({k:arrange}) - arranges every model with the options learned so far.</li>
<li>{t:auto_layout} ({k:auto_layout}) - a window with the method (rows, true outlines or a grid), spacing,
margin, turning and the starting corner.</li>
<li>{t:lay_fill}, {t:multiply}, {t:duplicate} ({k:duplicate}) and {t:align_menu}.</li>
</ul>
<p>The layout leaves room for the raft, and for the tab of a raft &amp; label raft.</p>
"""),
    ("supports", "Supports", """
<p>For resin, the {t:supports_card} card in the left panel has everything:</p>
<ul>
<li>{t:sup_auto} - support points for the selected model, or for all when none is selected. Supports are built
in the background and the view stays smooth.</li>
<li>{t:sup_add} ({k:sup_add}) - every click on the model adds one support at the green dot. Esc to finish.</li>
<li>{t:sup_remove} ({k:sup_remove}) - clicking a support removes it.</li>
<li>{t:sup_manual} - starts with no supports and adds one per click. {t:sup_clear} deletes them all.</li>
<li>{t:raft_menu} - raft type, thickness, margin, slope and height (chapter 8).</li>
</ul>
<p>{s:sla_model_type} (in the support settings) sets the supports: crowns / bridges, splints, guides and dentures
get no supports on the fitting surface. {s:sla_support_preset} - light, medium or heavy. {s:sla_support_minima} puts a support at every edge that starts in mid-air, so no part is left unsupported.</p>
<p>The {k:tool_keepout} tool marks an area that gets no supports. The button for unsupported surfaces paints red
every overhang no support reaches. A model printed directly on the plate (right click → direct print) gets
supports only once direct printing is turned off.</p>
{img:supports.png|A crown with supports and a raft &amp; label raft}
"""),
    ("raft", "The raft and the case code", """
<p>Raft types ({s:sla_raft_type}): solid, cross grid, hexagonal, mini (a small pad for each group of
supports), mini tiny (inside the tooth outline), <b>raft &amp; label</b>, <b>solid lite</b> and none.</p>
<h3>Solid lite</h3>
<p>A solid raft along the model's outline, 0.8 mm around it, with every support foot on it. Round every small
round part standing out of the outline - a ball at a bridge's end, for instance - the raft reaches about 2 mm
further out, so the round part stands inside the raft instead of over its edge. Plain corners and the rounded
outline of a whole tooth get no bulge.</p>
<h3>Raft &amp; label</h3>
<p>A narrow raft along the model's outline, 0.8 mm around it, with every support foot on it. At the model's end
(toward the right of the plate, or the back for a part lying along the plate) there is a crescent tab 5 mm wide
carrying the case code, embossed 0.4 mm. The code is taken from the SOD number in the file name (46614-R003 from
DAA-SOD260046614-044-P-…), and for a file without one, from the file name. If you switch to this raft after the
parts were arranged close together, click {t:layout_quick} ({k:arrange}) again to make room for the tab.</p>
{img:raft_label.png|Raft &amp; label: a narrow raft and a crescent tab with the code}
<h3>The code on other rafts</h3>
<p>{s:sla_raft_label_teeth} puts the code on crown and bridge rafts, and {s:sla_raft_label} puts the file name. {s:sla_raft_label_side}: underside (engraved and mirrored) or top
(embossed).</p>
<p>{s:bottom_xy_auto} (on by default): for a part printed straight on the plate, such as a model, the bottom
layers are pulled in by 0.2 mm so a label engraved in the base stays open and the base does not spread. Rafts are
not touched, and a value set by hand in {s:bottom_xy_compensation} takes over.</p>
<p class="note">The bottom layers are exposed for a long time, and the strong light tends to fill an engraving on
the underside. If the code does not come out in the print, an embossed code on top, or raft &amp; label, works
better.</p>
"""),
    ("tools", "Model tools", """
<ul>
<li><b>Hollowing and drain holes</b> (settings → Hollowing &amp; drain holes): closed cavity, open at the bottom or
solid base; add a drain hole with the {k:tool_hole} tool by clicking the model.</li>
<li><b>Label on the model</b> ({k:tool_label}): click the spot and type; Ctrl + wheel changes the size, Alt + wheel
turns it.</li>
<li><b>Measure</b> ({k:tool_measure}): two clicks - the distance is shown in the view.</li>
<li>{t:cut_height}, {t:split_parts}, {t:repair_mesh}, {t:repair_advanced}, {t:texture_title}.</li>
<li>{t:cutter_role} - a part that is not printed but cut out of the models it overlaps (for engraving and holes
of any shape).</li>
<li>{t:void_title} and {t:add_text} in {t:more} › {t:shapes}.</li>
</ul>
"""),
    ("oneclick", "One-click plate and auto prepare", """
<p>{t:ocp_button}: recognises each model's type, arranges the plate and creates supports, then shows a summary
with a fix for every warning (a model off the plate, a part without support, a cup that holds resin and more)
before slicing. The models' orientation is not changed.</p>
<p>{t:auto_prepare}: also orients every model automatically, then arranges and supports them.</p>
"""),
    ("slice", "Slicing and the preview", """
<p>{t:slice} ({k:slice}) slices the plate into layers. While you work the program slices in the background, so the
slice is usually ready at once. After slicing, switch to {t:preview}: drag the layer slider or use {k:layer_up}
and {k:layer_down}, and {t:layers_play} plays the layers. Below them are the print time, the amount of material,
the weight and the cost; the details are in {t:more} → {t:more_g_export} → {t:estimate_title}.</p>
<p>The section view cuts the models at the height you choose (or across, X / Y) to look inside.
{t:pixel_edit} lets you fix pixels in a layer before export.</p>
{img:preview.png|The layer preview}
"""),
    ("export", "Export and sending to the printer", """
<p>{t:export_print} ({k:export}) saves the print file in the printer's format: PRZ for Phrozen, CTB, GOO for
Elegoo, SL1, CHITUBOX ZIP, SLC / CLI for industrial SLA, and 3MF for PreForm / GrabCAD. The file
goes to the <b>print library</b> ({t:export_library_open} / {t:export_library_choose}), and {t:export_as} saves it
somewhere else. If the plate changed after slicing, slice again before exporting (otherwise the last slice is
exported, with a message).</p>
<ul>
<li>{t:report_save} - a job report with a picture, times and material; {t:report_auto} saves one with every
export.</li>
<li>{t:project_auto} - saves a project file next to every print file, so the plate can be opened again.</li>
<li>{t:export_stl} - the models with their supports as STL.</li>
<li>{t:net_title} - finds printers on the network and sends to them directly; {t:queue_title} - several jobs in a
row.</li>
<li>{t:fleet_title} - every printer of the lab on one screen: what each one prints, at which layer, when it ends, which resin
it has and what waits for it in the queue. Those needing attention and those finished (empty the plate) come first, then the
printing and free ones. Refreshes every 10 seconds; a click opens the queue, the right button pauses, resumes or stops a
print. Formlabs printers appear while PreForm Server runs, with their cartridge and the resin left in it.</li>
<li>{t:hist_menu} (Ctrl+H) - the print log: every send is logged by itself, one row per case (SOD) on the plate -
printer, resin, batch (LOT, an optional field in the send window), settings, date, who sent it from which computer, and
the doctor when the order file names one (no patient names). Search by case code, doctor or LOT, mark good / failed with a
note, export to CSV. Choose the log folder once on each computer - a shared folder on the lab's server, so every computer
sees one log; while the server is off the rows wait on the computer and move by themselves.</li>
<li>{t:res_title} - when a print sent from here ends, its end and the real print time are logged by themselves, and a
button in the top bar shows how many plates nobody marked yet. Mark each case good / failed (with a reason; in a case of several
models also which model failed - only that one is then printed again), or the whole
plate in one click. A print that ended well before its estimate gets a warning; an end nobody saw (UniSlicer was closed)
is said so, never guessed.</li>
<li>Printing again - in {t:res_title} one button puts only the failed cases on a plate, and in {t:hist_menu} the button
{t:again_one} does it for the chosen cases (click a case's picture to print only one of its models again) - with the models, supports, printer, resin and settings that were sent.
Nothing is sent by itself. For this every plate sent to a printer or saved as a print file is kept for three months next
to the shared log, or on this computer when no shared folder was chosen.</li>
<li>{t:exact_title} - the whole plate is sent again, the same print file, not sliced anew: in {t:hist_menu}, or in
{t:res_title} when the whole plate failed. The send window always opens first, and the file goes only to the printer it
was sent to or another of the same model (a Formlabs plate: only the same printer).</li>
<li>{t:zoe_board_title} (Ctrl+Shift+J) - the day's board again after it was closed, as it was left and on the printer it was planned for. On the board: arrows (or the mouse wheel) from plate to plate, and full screen / minimise like any window. A new request from ZOE goes to the window and board already open.</li>
<li>{t:zoe_menu} (Ctrl+J) - the jobs from the lists ZOE writes in the production folder. It opens on "All dates", where no case is
ticked by itself; choose one day to have its ready cases ticked and to plan its plates. Pick a department, tick cases, choose the printer and resin (when ZOE suggests one printer for all of them it is
picked for you) and click "Check what fits"; with supports the check counts the raft margin and the lift. "Plan the whole
day" shares every case out over plates: a column per plate with a top view in a colour per case; drag a case to another
plate (or right-click) and it moves only when it fits; "Load plate" in each column. The plan is kept for the day, and a
plate whose cases were all sent is locked. On the main plate each case has its own colour, with a legend above the model
list: a click on a case selects all its parts ("Colour by case" brings back the resin colour). "Load
onto the plate" loads the files straight from the server (no download), after checking they are the files ZOE listed. A
case does not split over plates; its models (and dies) may be allowed to go to another plate. A case with two versions of a part, a damaged
file or no _fixed is marked amber and not picked by itself. UniSlicer writes "loaded" / "sent" only to its own folder
(K:\\_unislicer\\status), and ZOE shows it next to the job - also for a case
whose files were opened straight from the day folder, once all its models were sent. The day's plate plan is written there too
(folder plans) so ZOE sees which case is planned on which plate - ZOE only reads it.</li>
<li>{t:fl_menu} - through PreForm Server: open PreForm → File → Start PreForm Server, click Connect, choose the
printer and the resin (picked for you from the resin chosen in UniSlicer) and send.</li>
<li>{t:remote_title} - all the printers (as in the "All printers" window) on your phone from anywhere, with a
Google account: view only, with notifications when a printer finishes, stops, ends in 10 minutes or the lab
computer disconnects. Choose the notifications and quiet hours on the page. The phone never talks to the printers
(UniSlicer must stay open on the computer).</li>
<li>{t:cad_title} - set a folder as the design software's export folder; every new file that arrives there is
loaded, recognised by job type and prepared automatically (orientation, supports and layout).</li>
</ul>
"""),
    ("projects", "Projects, undo and preferences", """
<p>{t:new_project} ({k:new_project}) clears the whole plate for a new job; the printer, the material and the
settings stay, and {k:undo} brings every model back. {t:save_project} ({k:save_project}) saves the whole plate - models, positions, supports and settings;
{t:open_project} opens it. {t:undo} ({k:undo}) and {t:redo} ({k:redo}) work for every action, supports and
loading included.</p>
<p>{t:mouse_menu}: {t:mouse_chitubox} or {t:mouse_classic} (appendix B). {t:theme}: light, dark, a branded theme,
{t:theme_tooth} - the white of the tooth and the black of the plate, as in the program's icon - {t:theme_neon} - a violet night, neon light and a pink glow, like an animated film - and {t:theme_logo} to show your lab's logo.</p>
"""),
    ("assistant", "The assistant", """
<p>The {t:assistant} checks the models in the background, learns from your changes (layouts, support corrections,
settings) and suggests improvements in the assistant panel. A plate layout you taught it is used by
{t:auto_layout}. The panel never opens by itself: when there is something new (a problem found, or after slicing and sending) the {t:assistant} lamp blinks, and you choose whether to open it.</p>
<p><b>{t:sup_rules_title}:</b> when you add or remove supports after {t:sup_auto}, UniSlicer remembers where: the
model type (crown / bridge, die, model …) and the zone of the part – {t:sup_zone_low}, {t:sup_zone_rim} or
{t:sup_zone_inner} – and at what spacing. The fixed support patterns never change by themselves: what is learned is only shown, until you tick {t:sup_learned_apply} (off by default).
With it ticked, after 3 different parts you corrected the same way, {t:sup_auto} adds
supports there by itself (a green dot under them) or thins them out, and the status line says how many. Ctrl+Z
goes back to the automatic supports only. The spacing and angle on screen never change; never on the fitting
surface and never under a part's minimum. Each rule can be switched off on its own in the assistant panel.</p>
"""),
    ("trouble", "Troubleshooting", """
<table class="grid">
<tr><th>Problem</th><th>What to do</th></tr>
<tr><td>A part is left in mid-air without support</td><td>Show the unsupported surfaces and add supports with
{k:sup_add}; check that {s:sla_support_minima} is on.</td></tr>
<tr><td>The code on the raft does not come out in the print</td><td>Raft &amp; label, or {s:sla_raft_label_side}: top, embossed.</td></tr>
<tr><td>A crown's openings were closed</td><td>{t:auto_close_holes} keeps the crown's opening; if it still
happens, turn it off and send the file in for a check.</td></tr>
<tr><td>A crown loaded upside down</td><td>Is {t:open_up_menu} on? Turn it by hand, or turn the option off.</td></tr>
<tr><td>Models touch each other</td><td>{t:layout_quick} ({k:arrange}) or more spacing in {t:auto_layout}.</td></tr>
<tr><td>Slow on an old computer</td><td>Without OpenGL 3.3 the program switches to software drawing by itself;
updating the graphics driver makes it faster.</td></tr>
<tr><td>An error message appeared</td><td>The assistant catches the error, keeps the program open and explains
what happened and how to fix it.</td></tr>
</table>
"""),
)
