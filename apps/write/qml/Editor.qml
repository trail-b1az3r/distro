import QtQuick
import QtQuick.Controls
import QtQuick.Controls.Material
import QtQuick.Dialogs
import QtQuick.Layouts
import QtWebEngine
import Write

// MDXL editor with a Material-inspired command ribbon and page preview.
Item {
    id: root
    property string path: ""
    property bool modified: false
    property int viewMode: 1   // 0 edit, 1 both, 2 preview, 3 document page
    property bool loading: false
    readonly property bool documentMode: viewMode === 3
    readonly property int renderedLength: renderer.html.length
    readonly property string syntax: highlighter.definition
    readonly property string renderError: renderer.error
    signal saveAsRequested()
    signal exportRequested()
    signal pdfRequested()

    function open(p) {
        saveNow()
        loading = true
        path = p
        area.text = Files.read(p)
        area.cursorPosition = 0
        loading = false
        modified = false
        renderer.render(area.text, true)
        area.forceActiveFocus()
    }

    function saveNow() {
        if (path && modified && Files.write(path, area.text))
            modified = false
    }

    function saveAs(p) {
        if (Files.write(p, area.text)) {
            path = p
            modified = false
        }
    }

    function exportWord(p) {
        exportError.text = Files.exportDocx(p, area.text)
                    ? qsTr("Exported Word document.")
                    : qsTr("Could not export this document.")
    }

    // A PDF is always made from the paged layout (Document view), one sheet per PDF page. Text stays text: the
    // print styles drop the shadows and filters that would make Chromium flatten a page into a picture.
    property string pendingPdf: ""
    function exportPdf(p) {
        exportError.text = qsTr("PDF export started.")
        pendingPdf = p
        if (!documentMode)
            viewMode = 3      // re-renders; the paginated page prints when it has loaded
        else
            preview.paginate()
    }

    // Lays the rendered document onto A4 sheets: a page-break marker starts a new sheet, and what does not fit moves
    // to the next one. The header and footer repeat on every sheet, with its number.
    readonly property string paginator: "(function(){
        if (document.body.classList.contains('write-paged')) return document.querySelectorAll('.write-sheet').length;
        const body = document.body;
        const header = body.querySelector('.write-header'), footer = body.querySelector('.write-footer');
        const skip = n => n === header || n === footer || (n.nodeType === 1 && ['STYLE','SCRIPT'].includes(n.tagName))
                          || (n.nodeType === 3 && !n.textContent.trim()) || n.nodeType === 8;
        let root = body;
        const blocks = [...body.childNodes].filter(n => !skip(n));
        if (blocks.length === 1 && blocks[0].nodeType === 1 && ['ARTICLE','MAIN','SECTION','DIV'].includes(blocks[0].tagName)
            && !blocks[0].classList.contains('write-page-break'))
            root = blocks[0];
        const nodes = [...root.childNodes].filter(n => !skip(n));
        const isBreak = n => n.nodeType === 1 && (n.classList.contains('write-page-break')
                             || (n.querySelector('.write-page-break') && !n.textContent.trim()));
        body.classList.add('write-paged');
        const sheets = [];
        let content = null;
        const sheet = () => {
            const page = document.createElement('section');
            page.className = 'write-sheet';
            if (header) page.appendChild(header.cloneNode(true));
            content = document.createElement('div');
            content.className = 'write-sheet-body';
            page.appendChild(content);
            if (footer) page.appendChild(footer.cloneNode(true));
            body.appendChild(page);
            sheets.push(page);
        };
        sheet();
        for (const node of nodes) {
            if (isBreak(node)) { sheet(); continue; }
            content.appendChild(node);
            // Too tall for what is left of this sheet: onto a new one (a block taller than a whole sheet stays).
            if (content.scrollHeight > content.clientHeight + 1 && content.childNodes.length > 1) {
                content.removeChild(node);
                sheet();
                content.appendChild(node);
            }
        }
        if (root !== body) root.remove();
        if (header) header.remove();
        if (footer) footer.remove();
        sheets.forEach((page, i) => {
            const number = document.createElement('div');
            number.className = 'write-page-number';
            number.textContent = (i + 1) + ' / ' + sheets.length;
            page.appendChild(number);
        });
        return sheets.length;
    })()"

    function sendEmail() {
        const url = "mailto:" + emailTo.text.trim()
            + "?subject=" + encodeURIComponent(emailSubject.text)
            + "&body=" + encodeURIComponent(emailBody.text)
        Qt.openUrlExternally(url)
        emailDialog.close()
    }

    function acceptChanges() {
        area.text = area.text.replace(/<ins>([\s\S]*?)<\/ins>/g, "$1")
                             .replace(/<del>[\s\S]*?<\/del>/g, "")
    }

    function rejectChanges() {
        area.text = area.text.replace(/<del>([\s\S]*?)<\/del>/g, "$1")
                             .replace(/<ins>[\s\S]*?<\/ins>/g, "")
    }

    function addComment(value) {
        const start = area.selectionStart >= 0 ? area.selectionStart : area.cursorPosition
        const end = area.selectionStart >= 0 ? area.selectionEnd : start
        if (end > start) {
            const selected = area.text.slice(start, end)
            area.remove(start, end)
            area.insert(start, "<mark>" + selected + "</mark>")
        }
        area.insert(area.text.length, "\n<!-- WRITE_COMMENT:" + value.replace(/-->/g, "") + " -->\n")
        area.forceActiveFocus()
    }

    function wrapSelection(before, after) {
        const start = area.selectionStart >= 0 ? area.selectionStart : area.cursorPosition
        const end = area.selectionStart >= 0 ? area.selectionEnd : start
        const selected = area.selectedText || qsTr("text")
        area.remove(start, end)
        area.insert(start, before + selected + after)
        area.select(start + before.length, start + before.length + selected.length)
        area.forceActiveFocus()
    }

    function prefixLine(prefix) {
        const lineStart = area.text.lastIndexOf("\n", Math.max(0, area.cursorPosition - 1)) + 1
        area.insert(lineStart, prefix)
        area.forceActiveFocus()
    }

    // An MDXL block (::: kind … :::) on lines of its own around the selection, or around `fallback` when nothing is
    // selected; the inner text is selected afterwards, ready to type over.
    function insertBlock(head, fallback, tail) {
        const start = area.selectionStart >= 0 ? area.selectionStart : area.cursorPosition
        const end = area.selectionStart >= 0 ? area.selectionEnd : start
        const inner = end > start ? area.getText(start, end) : fallback
        const before = start === 0 || area.text.charAt(start - 1) === "\n" ? "" : "\n"
        const lead = before + head + "\n"
        area.remove(start, end)
        area.insert(start, lead + inner + "\n" + tail + "\n")
        area.select(start + lead.length, start + lead.length + inner.length)
        area.forceActiveFocus()
    }

    function insertAtCursor(value) {
        area.insert(area.cursorPosition, value)
        area.forceActiveFocus()
    }

    // An image from disk: copied into the document's images/ folder and linked where the cursor is. JPEG XL is
    // decoded by Qt's image plugin (kimageformats), with whichever libjxl the system has, and kept as PNG, which
    // the preview and every export can show.
    function insertImage(source) {
        const link = Files.importImage(source, Files.dirOf(root.path))
        if (link === "") {
            imageError.text = Files.imageImportError(source)
            imageError.open()
            return
        }
        insertAtCursor("![" + Files.baseName(source) + "](" + link + ")")
        modified = true
    }

    FileDialog {
        id: imageDialog
        title: qsTr("Insert image")
        nameFilters: [qsTr("Images (*.png *.jpg *.jpeg *.webp *.gif *.svg *.avif *.bmp *.jxl)"), qsTr("All files (*)")]
        onAccepted: root.insertImage(Files.toPath(selectedFile))
    }
    MessageDialog {
        id: imageError
        title: qsTr("Could not insert the image")
        buttons: MessageDialog.Ok
    }

    // The word around a position in the editor: {start, end, text} (text empty when there is none).
    function wordAt(pos) {
        const letter = /[A-Za-z\u00C0-\u024F'\u2019]/
        let start = pos, end = pos
        while (start > 0 && letter.test(area.text.charAt(start - 1)))
            start--
        while (end < area.text.length && letter.test(area.text.charAt(end)))
            end++
        while (end > start && /['\u2019]/.test(area.text.charAt(end - 1)))
            end--
        return { start: start, end: end, text: area.text.slice(start, end) }
    }

    // Autocorrect the word just typed, before the space or punctuation that ends it goes in. Not inside inline code.
    function autocorrectBefore(pos) {
        if (!Spelling.autocorrect || area.selectedText.length)
            return
        const lineStart = area.text.lastIndexOf("\n", pos - 1) + 1
        if ((area.text.slice(lineStart, pos).match(/`/g) || []).length % 2 === 1)
            return
        const w = wordAt(pos)
        if (w.end !== pos || !w.text.length)
            return
        const fix = Spelling.correction(w.text)
        if (fix.length && fix !== w.text) {
            area.remove(w.start, w.end)
            area.insert(w.start, fix)
        }
    }

    // Right-click on a misspelled word: its suggestions, then the dictionary.
    property var spellWord: ({ start: 0, end: 0, text: "" })
    property var spellSuggestions: []
    function openSpellMenu(x, y) {
        const pos = area.positionAt(x, y)
        const w = wordAt(pos)
        spellWord = w
        spellSuggestions = (w.text.length && Spelling.isMisspelled(w.text)) ? Spelling.suggestions(w.text, 6) : []
        spellMenu.misspelled = w.text.length > 0 && Spelling.isMisspelled(w.text)
        spellMenu.popup(area, x, y)
    }
    function replaceSpellWord(value) {
        area.remove(spellWord.start, spellWord.end)
        area.insert(spellWord.start, value)
        area.forceActiveFocus()
    }

    Menu {
        id: spellMenu
        property bool misspelled: false
        Instantiator {
            model: root.spellSuggestions
            delegate: MenuItem {
                required property string modelData
                text: modelData
                font.weight: Font.DemiBold
                onTriggered: root.replaceSpellWord(modelData)
            }
            onObjectAdded: (index, object) => spellMenu.insertItem(index, object)
            onObjectRemoved: (index, object) => spellMenu.removeItem(object)
        }
        MenuItem {
            text: qsTr("No suggestions")
            enabled: false
            visible: spellMenu.misspelled && root.spellSuggestions.length === 0
            height: visible ? implicitHeight : 0
        }
        MenuItem {
            text: qsTr("Add “%1” to dictionary").arg(root.spellWord.text)
            visible: spellMenu.misspelled
            height: visible ? implicitHeight : 0
            onTriggered: Spelling.addToDictionary(root.spellWord.text)
        }
        MenuItem {
            text: qsTr("Ignore “%1”").arg(root.spellWord.text)
            visible: spellMenu.misspelled
            height: visible ? implicitHeight : 0
            onTriggered: Spelling.ignore(root.spellWord.text)
        }
        MenuSeparator { visible: spellMenu.misspelled; height: visible ? implicitHeight : 0 }
        MenuItem { text: qsTr("Cut"); enabled: area.selectedText.length > 0; onTriggered: area.cut() }
        MenuItem { text: qsTr("Copy"); enabled: area.selectedText.length > 0; onTriggered: area.copy() }
        MenuItem { text: qsTr("Paste"); enabled: area.canPaste; onTriggered: area.paste() }
        MenuItem { text: qsTr("Select all"); onTriggered: area.selectAll() }
    }

    onDocumentModeChanged: renderer.render(area.text, true)

    Timer { id: autosave; interval: 1500; onTriggered: root.saveNow() }

    Dialog {
        id: headerDialog
        title: qsTr("Document header")
        standardButtons: Dialog.Ok | Dialog.Cancel
        contentItem: TextField { id: headerText; placeholderText: qsTr("Text shown at the top of the document") }
        onAccepted: root.insertAtCursor("\n<!-- WRITE_HEADER:" + headerText.text.replace(/-->/g, "") + " -->\n")
    }
    Dialog {
        id: footerDialog
        title: qsTr("Document footer")
        standardButtons: Dialog.Ok | Dialog.Cancel
        contentItem: TextField { id: footerText; placeholderText: qsTr("Text shown at the bottom of the document") }
        onAccepted: root.insertAtCursor("\n<!-- WRITE_FOOTER:" + footerText.text.replace(/-->/g, "") + " -->\n")
    }
    Dialog {
        id: commentDialog
        title: qsTr("Add comment")
        standardButtons: Dialog.Ok | Dialog.Cancel
        contentItem: TextField { id: commentText; placeholderText: qsTr("Write a review comment") }
        onAccepted: if (commentText.text.trim().length)
                        root.insertAtCursor("\n<!-- WRITE_COMMENT:" + commentText.text.replace(/-->/g, "") + " -->\n")
    }
    Dialog {
        id: emailDialog
        title: qsTr("Send document by email")
        standardButtons: Dialog.Cancel
        modal: true
        contentItem: ColumnLayout {
            width: 420
            TextField { id: emailTo; Layout.fillWidth: true; placeholderText: qsTr("Recipient email address") }
            TextField { id: emailSubject; Layout.fillWidth: true; text: root.path ? Files.baseName(root.path) : ""; placeholderText: qsTr("Subject") }
            TextArea { id: emailBody; Layout.fillWidth: true; Layout.preferredHeight: 140; wrapMode: TextEdit.Wrap; text: qsTr("Please find the document below.\n\n") + area.text }
            Button {
                Layout.alignment: Qt.AlignRight
                text: qsTr("Send with Betterbird")
                enabled: Files.betterbirdInstalled() && emailTo.text.trim().length > 0
                onClicked: root.sendEmail()
            }
            Label {
                Layout.fillWidth: true
                wrapMode: Text.WordWrap
                text: Files.betterbirdInstalled() ? qsTr("Opens a message in Betterbird; review and send it there.")
                                                  : qsTr("Install Betterbird to enable email sending.")
                color: Theme.c.onSurfaceVariant
            }
        }
    }

    Highlighter {
        id: highlighter
        document: area.textDocument
        dark: Theme.dark
        fileName: root.path
    }

    MdxlRenderer {
        id: renderer
        // Document view: A4 sheets (794 × 1123 CSS px), made by root.paginator once the page has loaded. Until then the
        // body is one sheet, so nothing jumps. Preview shows a page break as a labelled rule.
        css: root.documentMode
             ? Theme.css(1.0) + "@page{size:A4;margin:0}"
               + "body:not(.write-paged){box-sizing:border-box!important;width:794px!important;min-height:1123px!important;margin:28px auto!important;padding:76px 82px!important;background:#fff!important;color:#202124!important;box-shadow:0 8px 36px #0003!important}"
               + "body{line-height:1.75!important}body.write-paged{margin:0!important;padding:28px 0!important;width:auto!important;background:transparent!important}"
               + ".write-sheet{box-sizing:border-box;position:relative;width:794px;height:1123px;margin:0 auto 28px;padding:76px 82px 64px;background:#fff;color:#202124;box-shadow:0 8px 36px #0003;display:flex;flex-direction:column;overflow:hidden}"
               + ".write-sheet-body{flex:1 1 auto;min-height:0;overflow:hidden}.write-sheet-body>:first-child{margin-top:0}"
               + ".write-page-number{position:absolute;left:0;right:0;bottom:30px;text-align:center;font-size:11px;color:#80868b}"
               + ".write-page-break{height:0;margin:0;border:0}body a{color:#315fba!important}"
               // MDXL's cards, chats, badges and timelines on white paper, whatever the app's theme; nothing moves.
               + "body .mdxl-card{background:#f6f7f4;border-color:#d9ddd4}body .mdxl-card-title{color:#202124}"
               + "body .mdxl-msg{background:#eef0ec}body .mdxl-msg-right{background:#e1ecd8}body .mdxl-who,body .mdxl-small{color:#5f6368}"
               + "body .mdxl-badge{background:#eef0ec;color:#202124;border-color:#c9cfc2}body .mdxl-glow{color:#202124}"
               + "body .mdxl-timeline{margin-left:.45rem;border-left-color:#c9cfc2}body .mdxl-timeline li::before{background:#5f8f2e;box-shadow:0 0 0 3px #fff}"
               + "body .mdxl-when{color:#315fba}body .mdxl-tip{border-bottom-color:#315fba}body .mdxl-wave span{animation:none!important}body th{background:#f1f3f4;color:#202124}"
               + "body .mdxl-card,body .mdxl-msg,body .mdxl-timeline li{break-inside:avoid}"
               + "@media print{html,body.write-paged{padding:0!important;margin:0!important;background:#fff!important}"
               + ".write-sheet{margin:0;height:1122px;box-shadow:none;break-after:page;page-break-after:always}.write-sheet:last-child{break-after:auto;page-break-after:auto}"
               + "*{box-shadow:none!important;text-shadow:none!important;filter:none!important;backdrop-filter:none!important;-webkit-backdrop-filter:none!important}}"
             : Theme.css(1.0) + ".write-page-break{position:relative;height:0;margin:2.2em 0;border-top:1px dashed #8889}"
               + ".write-page-break::after{content:'Page break';position:absolute;left:50%;top:-.75em;transform:translateX(-50%);padding:0 .6em;font-size:.72em;color:#888;background:inherit}"
        onHtmlChanged: if (html) preview.loadHtml(html, Files.toUrl(Files.dirOf(root.path) + "/"))
    }

    ColumnLayout {
        anchors.fill: parent
        spacing: 0

        RowLayout {
            Layout.fillWidth: true
            Layout.margins: 12
            Layout.leftMargin: 20
            spacing: 8
            Label {
                Layout.fillWidth: true
                text: root.path ? Files.baseName(root.path) : qsTr("Nothing open")
                font.pixelSize: 22
                font.weight: Font.DemiBold
                elide: Text.ElideRight
                color: Theme.c.onSurface
            }
            Repeater {
                model: [qsTr("Edit"), qsTr("Both"), qsTr("Preview"), qsTr("Document")]
                delegate: Button {
                    required property int index
                    required property string modelData
                    text: modelData
                    flat: root.viewMode !== index
                    highlighted: root.viewMode === index
                    onClicked: root.viewMode = index
                }
            }
            Button {
                text: qsTr("Export PDF")
                flat: true
                enabled: root.path !== ""
                onClicked: root.pdfRequested()
            }
            Button {
                text: qsTr("Export DOCX")
                flat: true
                enabled: root.path !== ""
                onClicked: root.exportRequested()
            }
            Button {
                text: qsTr("Save")
                flat: true
                enabled: root.path !== ""
                onClicked: root.saveNow()
            }
            Button {
                text: qsTr("Save as…")
                flat: true
                enabled: root.path !== ""
                onClicked: root.saveAsRequested()
            }
        }

        // Formatting commands use MDXL, so documents remain portable and
        // render identically in the MDXL previewer and other compatible apps.
        Flickable {
            Layout.fillWidth: true
            implicitHeight: 48
            contentWidth: ribbon.implicitWidth
            clip: true
            visible: root.path !== "" && root.viewMode !== 2 && root.viewMode !== 3
            RowLayout {
                id: ribbon
                height: 44
                spacing: 2
                ToolButton { text: qsTr("Heading"); onClicked: root.prefixLine("## ") }
                ToolButton { text: qsTr("Bold"); onClicked: root.wrapSelection("**", "**") }
                ToolButton { text: qsTr("Italic"); onClicked: root.wrapSelection("*", "*") }
                ToolButton { text: qsTr("Strike"); onClicked: root.wrapSelection("~~", "~~") }
                ToolButton { text: qsTr("Link"); onClicked: root.wrapSelection("[", "](https://)") }
                ToolButton { text: qsTr("Image"); enabled: root.path !== ""; onClicked: imageDialog.open() }
                ToolButton { text: qsTr("Color"); onClicked: root.insertAtCursor("/col//Colored text /col#B7F77A//") }
                ToolButton {
                    id: styleButton
                    text: qsTr("Style \u25BE")
                    onClicked: styleMenu.popup(styleButton, 0, styleButton.height)
                    // MDXL's text styles, around the selection.
                    Menu {
                        id: styleMenu
                        MenuItem { text: qsTr("Underline"); onTriggered: root.wrapSelection("/u//", "/u//") }
                        MenuItem { text: qsTr("Bigger"); onTriggered: root.wrapSelection("/big//", "/big//") }
                        MenuItem { text: qsTr("Smaller"); onTriggered: root.wrapSelection("/sml//", "/sml//") }
                        MenuItem { text: qsTr("Badge"); onTriggered: root.wrapSelection("/bdg//", "/bdg//") }
                        MenuItem { text: qsTr("Coloured badge"); onTriggered: root.wrapSelection("/bdg#2E8BF2//", "/bdg//") }
                        MenuItem { text: qsTr("Gradient"); onTriggered: root.wrapSelection("/grad#FF5F57#4DB6FF//", "/grad//") }
                        MenuItem { text: qsTr("Wave"); onTriggered: root.wrapSelection("/wave//", "/wave//") }
                        MenuItem { text: qsTr("Glow"); onTriggered: root.wrapSelection("/glow//", "/glow//") }
                        MenuItem { text: qsTr("Tooltip"); onTriggered: root.wrapSelection("/tip//", "//" + qsTr("Tooltip text") + "/tip//") }
                        MenuItem { text: qsTr("Ruby (reading above)"); onTriggered: root.wrapSelection("/rb//", "//" + qsTr("reading") + "/rb//") }
                        MenuSeparator {}
                        MenuItem { text: qsTr("Centre line"); onTriggered: root.wrapSelection("->", "<-") }
                    }
                }
                ToolButton {
                    id: blocksButton
                    text: qsTr("Blocks \u25BE")
                    onClicked: blocksMenu.popup(blocksButton, 0, blocksButton.height)
                    // MDXL's ::: blocks, around the selection (or with sample text to type over).
                    Menu {
                        id: blocksMenu
                        MenuItem { text: qsTr("Columns"); onTriggered: root.insertBlock("::: columns", qsTr("Left column") + "\n:::|\n" + qsTr("Right column"), ":::") }
                        MenuItem { text: qsTr("Card"); onTriggered: root.insertBlock("::: card " + qsTr("Title"), qsTr("Card text"), ":::") }
                        MenuItem { text: qsTr("Timeline"); onTriggered: root.insertBlock("::: timeline", "2025 :: " + qsTr("First event") + "\n2026 :: " + qsTr("Next event"), ":::") }
                        MenuItem { text: qsTr("Chat"); onTriggered: root.insertBlock("::: chat", qsTr("Ana") + ": " + qsTr("Hello!") + "\n" + qsTr("Ben") + ": " + qsTr("Hi, how are you?"), ":::") }
                    }
                }
                ToolButton { text: qsTr("Quote"); onClicked: root.prefixLine("> ") }
                ToolButton { text: qsTr("Bullets"); onClicked: root.prefixLine("- ") }
                ToolButton { text: qsTr("Numbered"); onClicked: root.prefixLine("1. ") }
                ToolButton { text: qsTr("Checklist"); onClicked: root.prefixLine("- [ ] ") }
                ToolButton { text: qsTr("Inline code"); onClicked: root.wrapSelection("`", "`") }
                ToolButton { text: qsTr("Code block"); onClicked: root.insertAtCursor("\n\n```\n\n```\n") }
                ToolButton { text: qsTr("Table"); onClicked: root.insertAtCursor("\n| Column 1 | Column 2 |\n| --- | --- |\n| | |\n") }
                ToolButton { text: qsTr("Page break"); onClicked: root.insertAtCursor("\n\n<!-- WRITE_PAGE_BREAK -->\n\n") }
                ToolButton { text: qsTr("Header"); onClicked: headerDialog.open() }
                ToolButton { text: qsTr("Footer"); onClicked: footerDialog.open() }
                ToolButton { text: qsTr("Comment"); onClicked: commentDialog.open() }
                ToolButton { text: qsTr("Track insertion"); onClicked: root.wrapSelection("<ins>", "</ins>") }
                ToolButton { text: qsTr("Track deletion"); onClicked: root.wrapSelection("<del>", "</del>") }
                ToolButton { text: qsTr("Accept changes"); onClicked: root.acceptChanges() }
                ToolButton { text: qsTr("Reject changes"); onClicked: root.rejectChanges() }
                ToolButton { text: qsTr("Email"); enabled: Files.betterbirdInstalled(); onClicked: emailDialog.open() }
                ToolButton { text: qsTr("Undo"); onClicked: area.undo() }
                ToolButton { text: qsTr("Redo"); onClicked: area.redo() }
                ToolSeparator {}
                ToolButton {
                    text: qsTr("Spelling")
                    checkable: true
                    checked: Spelling.enabled
                    enabled: Spelling.available
                    onToggled: Spelling.enabled = checked
                }
                ToolButton {
                    text: qsTr("Autocorrect")
                    checkable: true
                    checked: Spelling.autocorrect
                    onToggled: Spelling.autocorrect = checked
                }
            }
        }

        SplitView {
            Layout.fillWidth: true
            Layout.fillHeight: true
            visible: root.path !== ""

            Rectangle {
                SplitView.fillWidth: root.viewMode === 0
                SplitView.preferredWidth: parent.width / 2
                visible: root.viewMode !== 2 && root.viewMode !== 3
                color: Qt.rgba(Qt.color(Theme.c.surfaceContainerLow).r, Qt.color(Theme.c.surfaceContainerLow).g, Qt.color(Theme.c.surfaceContainerLow).b, 0.80)
                radius: 28
                ScrollView {
                    anchors.fill: parent
                    anchors.margins: 4
                    TextArea {
                        id: area
                        wrapMode: TextArea.Wrap
                        textFormat: TextEdit.PlainText
                        font.family: Theme.mono
                        font.pixelSize: 15
                        color: Theme.c.onSurface
                        selectionColor: Theme.c.primaryContainer
                        selectedTextColor: Theme.c.onPrimaryContainer
                        leftPadding: 24
                        rightPadding: 24
                        topPadding: 20
                        bottomPadding: 20
                        background: null
                        placeholderText: qsTr("Write in MDXL…")
                        // Autocorrect runs as a word ends: the key still goes in afterwards.
                        Keys.onPressed: (event) => {
                            if (event.key === Qt.Key_Space || event.key === Qt.Key_Return || event.key === Qt.Key_Enter
                                    || (event.text.length === 1 && ".,;:!?)".indexOf(event.text) >= 0))
                                root.autocorrectBefore(area.cursorPosition)
                            event.accepted = false
                        }
                        TapHandler {
                            acceptedButtons: Qt.RightButton
                            onTapped: (eventPoint) => root.openSpellMenu(eventPoint.position.x, eventPoint.position.y)
                        }
                        onTextChanged: {
                            if (root.loading)
                                return
                            root.modified = true
                            autosave.restart()
                            renderer.render(text)
                        }
                    }
                }
            }

            Rectangle {
                SplitView.fillWidth: true
                visible: root.viewMode !== 0
                color: Qt.rgba(Qt.color(root.documentMode ? Theme.c.surfaceContainer : Theme.c.surface).r, Qt.color(root.documentMode ? Theme.c.surfaceContainer : Theme.c.surface).g, Qt.color(root.documentMode ? Theme.c.surfaceContainer : Theme.c.surface).b, 0.78)
                radius: 28
                clip: true
                WebEngineView {
                    id: preview
                    anchors.fill: parent
                    anchors.margins: 4
                    backgroundColor: Theme.c.surface
                    function paginate() {
                        runJavaScript(root.paginator, function(sheets) {
                            if (root.pendingPdf === "")
                                return
                            const out = root.pendingPdf
                            root.pendingPdf = ""
                            printToPdf(out, WebEngineView.A4, WebEngineView.Portrait)
                        })
                    }
                    onLoadingChanged: function(request) {
                        if (request.status === WebEngineLoadingInfo.LoadSucceededStatus && root.documentMode)
                            paginate()
                    }
                    onPdfPrintingFinished: function(filePath, success) {
                        exportError.text = success ? qsTr("Exported PDF.") : qsTr("Could not export the PDF.")
                    }
                    onNavigationRequested: function(request) {
                        if (request.navigationType === WebEngineNavigationRequest.LinkClickedNavigation) {
                            Qt.openUrlExternally(request.url)
                            request.reject()
                        }
                    }
                }
            }
        }

        Label {
            Layout.fillWidth: true
            Layout.fillHeight: true
            visible: root.path === ""
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
            text: qsTr("Start a note with the pencil button, or open one from Notes or Books.")
            color: Theme.c.onSurfaceVariant
        }

        RowLayout {
            Layout.fillWidth: true
            Layout.leftMargin: 20
            Layout.rightMargin: 20
            Layout.topMargin: 6
            Layout.bottomMargin: 8
            spacing: 18
            visible: root.path !== ""
            Label { text: qsTr("%1 words").arg(Files.words(area.text)); color: Theme.c.onSurfaceVariant }
            Label { text: qsTr("%1 characters").arg(area.length); color: Theme.c.onSurfaceVariant }
            Label { text: highlighter.definition; color: Theme.c.onSurfaceVariant }
            Label {
                text: !Spelling.available ? qsTr("No spelling dictionary")
                      : Spelling.enabled ? qsTr("Spelling: %1").arg(Spelling.language) : qsTr("Spelling off")
                color: Theme.c.onSurfaceVariant
            }
            Label { text: root.documentMode ? qsTr("Document layout") : ""; color: Theme.c.onSurfaceVariant }
            Label {
                id: exportError
                text: ""
                color: Theme.c.primary
            }
            Label {
                Layout.fillWidth: true
                text: renderer.error
                color: Theme.c.error
                elide: Text.ElideRight
            }
            Label { text: root.modified ? qsTr("Saving…") : qsTr("Saved"); color: Theme.c.onSurfaceVariant }
        }
    }
}
