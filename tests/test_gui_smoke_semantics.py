"""Installed-window checks must follow UI state independently of display language."""
import ast
import json
from pathlib import Path
import subprocess
import unittest


class GuiSmokeSemanticsTests(unittest.TestCase):
    def test_update_view_acceptance_uses_status_in_every_interface_language(self):
        root = Path(__file__).resolve().parents[1]
        tree = ast.parse((root / 'src/shaq_daily_oracle/desktop.py').read_text())
        loop = next(node for node in ast.walk(tree) if isinstance(node, ast.While)
                    and any(isinstance(value, ast.Constant)
                            and value.value == 'Native software update view failed'
                            for item in node.orelse for value in ast.walk(item)))
        condition = next(node for node in loop.body if isinstance(node, ast.If)).test.args[0].value
        script = r'''
const assert=require('node:assert/strict');
const check=new Function('document','return '+CONDITION);
const dialog={open:true},indicator={dataset:{status:'no_release'}},detail={textContent:''};
const nodes={'#software-update-modal':dialog,'#software-update-button':indicator,
 '#software-update-detail':detail,'#software-update-detail h3':{}};
const document={querySelector:selector=>nodes[selector]};
for(const title of ['暂无适用安装包','暫無適用安裝套件','No compatible installer']){
 detail.textContent=title;assert.ok(check(document),title);
}
dialog.open=false;assert.ok(!check(document),'a closed dialog is not rendered acceptance');
dialog.open=true;indicator.dataset.status='checking';assert.ok(!check(document),'a pending status is not completion');
indicator.dataset.status='no_release';nodes['#software-update-detail h3']=null;
assert.ok(!check(document),'the result heading must be rendered');
'''.replace('CONDITION', json.dumps(condition))
        result = subprocess.run(['node', '-'], input=script, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
