from pathlib import Path
import unittest
from jinja2 import Environment,FileSystemLoader
ROOT=Path(__file__).resolve().parents[1]
class StudioLayoutTests(unittest.TestCase):
    def test_both_feature_templates(self):
        env=Environment(loader=FileSystemLoader(ROOT/"app/templates"))
        for kind in ("extractor","analyzer"):
            html=env.get_template("studio.html").render(page={"key":kind,"title":kind})
            for key in ("new","queue","results"):
                self.assertEqual('data-view="'+key+'"' in html,kind!="extractor" or key!="queue")
                self.assertIn('id="studio-'+key+'"',html)
            self.assertNotIn("/api/v1/studio/performance-report",html)
            self.assertNotIn("Submit input and processing settings",html)
            self.assertNotIn('name="source_kind"',html)
            self.assertEqual('id="reference-files"' in html,kind=="extractor")
            self.assertEqual("Advanced settings" in html,kind=="analyzer")
    def test_two_input_row(self):
        env=Environment(loader=FileSystemLoader(ROOT/"app/templates"))
        html=env.get_template("studio.html").render(page={"key":"extractor","title":"Clip Extractor"})
        row=html.split('studio-input-row">',1)[1].split('<div id="reference-details">',1)[0]
        for control in ('name="source"','name="output_folder"','name="reference_mode"','id="reference-browse"','id="saved-reference"'):
            self.assertIn(control,row)
        self.assertNotIn('id="reference-preview"',row)
        css=(ROOT/"app/static/studio.css").read_text()
        self.assertIn("grid-template-columns:repeat(2,minmax(0,1fr))",css)
        for name in ("output_folder","reference_mode","mode","threshold","scan_quality"):
            self.assertIn('name="'+name+'" type="hidden"',row)
        self.assertLess(html.index('id="studio-new"'),html.index('id="studio-queue"'))
        self.assertNotIn('data-view="queue"',html)
        js=(ROOT/"app/static/studio.js").read_text()
        self.assertIn('view==="new"&&p.dataset.panel==="queue"',js)
    def test_gpu_template_compact(self):
        html=(ROOT/"app/templates/gpu.html").read_text()
        self.assertEqual(html.count("/api/v1/studio/performance-report"),1)
        for name in ("gpu-connection","gpu-automation","gpu-defaults","gpu-proxy","gpu-groq"):
            self.assertIn('data-open-dialog="'+name+'"',html)
            self.assertIn('<dialog id="'+name+'"',html)
            self.assertLess(html.index('data-open-dialog="'+name+'"'),html.index("Worker status"))
        self.assertEqual(html.count("data-close-dialog"),5)
        self.assertIn("Save Connection Settings",html)
        self.assertIn("Save Automation Settings",html)
        css=(ROOT/"app/static/studio.css").read_text()
        self.assertIn(".gpu-settings-bar{display:grid;grid-template-columns:repeat(4",css)
        js=(ROOT/"app/static/gpu.js").read_text()
        self.assertIn("dialog.showModal()",js)
        self.assertIn("connection?f[k].value.trim():savedConfig[k]",js)
        self.assertIn("automation?Number(f[k].value):savedConfig[k]",js)
        self.assertIn('name="hours"',html)
        self.assertIn('value="24" selected',html)
        self.assertNotIn("Use a separate dedicated ClipCutter group",html)
        self.assertIn('id="gpu-capability"',html)
        self.assertNotIn("<h2>GPU Config</h2>",html)
        self.assertNotIn('id="intake-capability"',html)
        self.assertGreater(html.index('id="gpu-capability"'),html.index("Worker status"))
        for action in ("start","stop"):
            self.assertIn('id="gpu-'+action+'" disabled',html)
        for action in ("pause","resume","retry"):
            self.assertNotIn('id="gpu-'+action+'"',html)

    def test_cached_gpu_status_does_not_flash_loading_or_rebuild_unchanged_rows(self):
        js=(ROOT/"app/static/gpu.js").read_text()
        self.assertIn('if(live){setDisabled("gpu-refresh",true);setText("gpu-status","Checking SaladCloud…");}',js)
        self.assertIn('if(el.textContent!==value)el.textContent=value;',js)
        self.assertIn('if(signature!==instanceSignature)',js)
        self.assertIn('api(live?"/status":"/status/cached")',js)
        self.assertNotIn('if(!$("gpu-instances").children.length)',js)

    def test_start_worker_requires_stopped_group(self):
        js=(ROOT/"app/static/gpu.js").read_text()
        self.assertIn('start:status==="stopped"',js)
        self.assertIn('pending==="stop"||status==="stopping"',js)
        self.assertIn('if(pending==="start")return {start:false,stop:false}',js)
        self.assertIn('return {start:status==="stopped",stop:status==="running"};',js)
        self.assertIn('const pending=s.status==="stop_pending_confirmation"?"stop":s.status==="start_pending_confirmation"?"start":null;',js)
        self.assertNotIn('workerButtons(workerGroupStatus,s.action,',js)
        self.assertIn('workerGroupStatus=result.status;workerObservedAt=result.observed_at??null;updatePower();',js)
        self.assertIn('workerGroupStatus=null;workerObservedAt=null;updatePower();',js)
        self.assertIn('if(acting||trigger.disabled)return',js)

    def test_delete_without_browser_popup(self):
        js=(ROOT/"app/static/studio.js").read_text()
        self.assertNotIn("confirm(",js)
        self.assertIn('await api("/requests/"+job.id,"DELETE")',js)
        self.assertIn("deleting.has(job.id)",js)
        self.assertIn("deleted.add(job.id)",js)

    def test_identity_library_controls(self):
        env=Environment(loader=FileSystemLoader(ROOT/"app/templates"))
        html=env.get_template("studio.html").render(page={"key":"extractor","title":"Clip Extractor"})
        for id in ("saved-reference","reference-files","reference-browse","reference-delete","reference-delete-confirm","output-zip","output-jobs"):
            self.assertIn('id="'+id+'"',html)
        self.assertNotIn('id="identity-import"',html)
        self.assertNotIn('id="identity-drive-link"',html)
        self.assertIn("Upload from PC",html)
        self.assertNotIn('id="identity-dialog"',html)
        self.assertNotIn('id="identity-add"',html)
        js=(ROOT/"app/static/studio.js").read_text()
        self.assertIn('library_action:"save_reference"',js)
        self.assertIn("await loadLibrary(result.id)",js)
        self.assertIn('api("/identity-requests","POST"',js)
        self.assertNotIn('library_action:"import"',(ROOT/"app/static/studio.js").read_text())
        self.assertNotIn('id="identity-dialog"',env.get_template("studio.html").render(page={"key":"analyzer","title":"Person Analyzer"}))

    def test_bulk_output_controls(self):
        env=Environment(loader=FileSystemLoader(ROOT/"app/templates"))
        html=env.get_template("studio.html").render(page={"key":"extractor","title":"Clip Extractor"})
        for control in ("output-download-all","output-delete-all","output-bulk-dialog","output-bulk-submit"):
            self.assertIn('id="'+control+'"',html)
            self.assertNotIn('id="'+control+'"',env.get_template("studio.html").render(page={"key":"analyzer","title":"Analyzer"}))
        self.assertIn('value="single"',html)
        self.assertIn('value="separate"',html)
        js=(ROOT/"app/static/studio.js").read_text()
        self.assertIn('api("/outputs/bulk/prepare","POST",{layout})',js)
        self.assertIn("/outputs/bulk/zip/",js)
        self.assertIn('confirmation:"delete_all"',js)

    def test_completed_jobs_expand_inline(self):
        env=Environment(loader=FileSystemLoader(ROOT/"app/templates"))
        html=env.get_template("studio.html").render(page={"key":"extractor","title":"Clip Extractor"})
        for control in ("output-jobs","output-job-detail","output-parking","output-job-status"):
            self.assertIn('id="'+control+'"',html)
        self.assertNotIn('id="result-request"',html)
        self.assertNotIn('id="output-identity-filter"',html)
        js=(ROOT/"app/static/studio.js").read_text()
        self.assertIn('renderOutputJobs(complete)',js)
        self.assertIn('row.body.append($("output-job-detail"))',js)
        self.assertIn('Download JSON',js)
        self.assertIn('/gpu-scan-json',js)
        self.assertIn('job.gpu_scan_available',js)
        self.assertIn('downloadZip(job.id,true,zip)',js)
        self.assertIn('deleteJob(job,remove,$("output-job-status"))',js)
        self.assertNotIn('Rename clip',js)
        self.assertNotIn('action:"rename"',js)

    def test_review_preview_and_output_view(self):
        env=Environment(loader=FileSystemLoader(ROOT/"app/templates"))
        html=env.get_template("studio.html").render(page={"key":"extractor","title":"Clip Extractor"})
        for control in ("review-video","review-timeline","review-seek","output-view"):
            self.assertIn('id="'+control+'"',html)
        self.assertNotIn("Scan settings",html)
        self.assertNotIn("Encoding settings",html)
        gpu=(ROOT/"app/templates/gpu.html").read_text()
        self.assertIn("Extractor Defaults",gpu)
        for label in ("Reference source","Match threshold","Scan quality","Default Output Drive Folder"):
            self.assertIn(label,gpu)
        other=env.get_template("studio.html").render(page={"key":"analyzer","title":"Analyzer"})
        self.assertNotIn('id="review-video"',other)
        self.assertNotIn('id="output-view"',other)

    def test_analyzer_dominance_controls(self):
        env=Environment(loader=FileSystemLoader(ROOT/"app/templates"))
        html=env.get_template("studio.html").render(page={"key":"analyzer","title":"Analyzer"})
        self.assertIn('name="dominant_face_ratio"',html)
        self.assertNotIn('name="dominant_face_ratio"',env.get_template("studio.html").render(page={"key":"extractor","title":"Extractor"}))

    def test_batch_rename_controls(self):
        env=Environment(loader=FileSystemLoader(ROOT/"app/templates"))
        html=env.get_template("studio.html").render(page={"key":"extractor","title":"Clip Extractor"})
        for name in ("batch-rename-dialog","batch-rename-name","batch-rename-save","batch-rename-cancel"):
            self.assertIn('id="'+name+'"',html)
        js=(ROOT/"app/static/studio.js").read_text()
        self.assertEqual(js.count('button("Rename",()=>openBatchRename(job))'),2)
        self.assertIn('if(job.batch_name)return job.batch_name;',js)
        self.assertIn('"/batch-name","PATCH"',js)

    def test_youtube_batch_display_id(self):
        js=(ROOT/"app/static/studio.js").read_text()
        self.assertIn('job.input?.source_kind==="youtube"',js)
        self.assertIn('source.searchParams.get("v")',js)
        self.assertIn('return job.id.slice(0,8)',js)
        self.assertEqual(js.count('job.identity_name+" · ":"Job ")+displayJobId(job)'),2)
        self.assertIn('tr.dataset.requestId=job.id',js)
        self.assertIn('downloadZip(job.id,true,zip)',js)

    def test_auto_approve_export_control(self):
        env=Environment(loader=FileSystemLoader(ROOT/"app/templates"))
        html=env.get_template("studio.html").render(page={"key":"extractor","title":"Clip Extractor"})
        self.assertIn('name="auto_approve_export"',html)
        self.assertNotIn('name="auto_approve_export"',env.get_template("studio.html").render(page={"key":"analyzer","title":"Analyzer"}))
        js=(ROOT/"app/static/studio.js").read_text()
        self.assertIn('auto_approve_export:bool("auto_approve_export")',js)
        self.assertIn("cfg.auto_approve_export??true",js)

    def test_extractor_queue_pagination(self):
        env=Environment(loader=FileSystemLoader(ROOT/"app/templates"))
        html=env.get_template("studio.html").render(page={"key":"extractor","title":"Clip Extractor"})
        analyzer=env.get_template("studio.html").render(page={"key":"analyzer","title":"Analyzer"})
        for control in ("queue-pagination","queue-page-prev","queue-page-status","queue-page-next"):
            self.assertIn('id="'+control+'"',html)
            self.assertNotIn('id="'+control+'"',analyzer)
        js=(ROOT/"app/static/studio.js").read_text()
        self.assertIn("const QUEUE_PAGE_SIZE=10;",js)
        self.assertIn("jobs.slice(start,start+QUEUE_PAGE_SIZE)",js)
        self.assertIn("queuePage=page.page",js)
        self.assertIn("renderQueueRows(data.requests)",js)
        self.assertIn('kind!=="extractor"||item.state!=="completed"',js)
        self.assertIn("refreshQueueWorker(data.paused,data.requests)",js)
        self.assertIn("renderOutputJobs(complete)",js)

    def test_extractor_concat_queue_layout(self):
        env=Environment(loader=FileSystemLoader(ROOT/"app/templates"))
        html=env.get_template("studio.html").render(page={"key":"extractor","title":"Clip Extractor"})
        self.assertIn("Production queue",html)
        self.assertNotIn('id="queue-start"',html)
        self.assertIn('id="queue-pause"',html)
        self.assertIn('id="queue-resume"',html)
        self.assertIn('id="queue-worker-status"',html)
        self.assertIn('id="request-rows" class="studio-queue-jobs"',html)
        self.assertNotIn("<th>Progress</th>",html)
        other=env.get_template("studio.html").render(page={"key":"analyzer","title":"Analyzer"})
        self.assertNotIn('id="queue-start"',other)
        self.assertIn("<th>Progress</th>",other)
        js=(ROOT/"app/static/studio.js").read_text()
        self.assertIn('gpuAPI("/status/cached")',js)
        self.assertIn('scheduler?.display_status',js)
        self.assertIn('job.message.startsWith("Waiting for GPU:")?queueJobStatus(job.message)',js)
        self.assertNotIn('gpuAPI("/actions/start","POST")',js)
        self.assertNotIn('queue-start',js)
        self.assertIn('queueCommand("pause")',js)
        self.assertIn('queueCommand("resume")',js)


    def test_transcript_extractor_is_one_continuous_queue_page(self):
        html=(ROOT/"app/templates/transcript.html").read_text()
        js=(ROOT/"app/static/transcript.js").read_text()
        self.assertNotIn("studio-subtabs",html)
        self.assertNotIn('data-view=',html)
        self.assertNotIn('data-panel=',html)
        self.assertIn('id="transcript-form"',html)
        self.assertIn('id="transcript-jobs"',html)
        self.assertIn('id="transcript-pause"',html)
        self.assertIn('id="transcript-resume"',html)
        self.assertLess(html.index('id="transcript-new"'),html.index('id="transcript-queue"'))
        self.assertIn('Add to Queue',html)
        self.assertIn('Paste the next YouTube URL',js)
        self.assertIn('"/"+encodeURIComponent(job.id)+"/name","PATCH"',js)
        self.assertIn('"/"+encodeURIComponent(job.id),"DELETE"',js)
        self.assertIn('download(job,"srt")',js)
        self.assertIn('expanded.has(job.id)',js)
