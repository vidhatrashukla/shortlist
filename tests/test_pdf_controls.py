import json
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from pypdf import PdfReader, PdfWriter
from pypdf.generic import NameObject,DecodedStreamObject
from demo import fixture
from shortlist import render

class PDFNegativeControls(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp=tempfile.TemporaryDirectory(); cls.root=Path(cls.tmp.name)
        cls.report=render.build(fixture('profile'),fixture('draft'),cls.root/'base')
        if not cls.report['pass']: raise AssertionError(cls.report)
    @classmethod
    def tearDownClass(cls): cls.tmp.cleanup()
    def check(self,path): return render.pdf_checks(path,self.report['expected'],self.report['links'])['errors']
    def mutation(self,name,change):
        r=PdfReader(self.root/'base'/'resume.pdf'); change(r); w=PdfWriter(clone_from=r);path=self.root/(name+'.pdf')
        with path.open('wb') as f:w.write(f)
        return self.check(path)
    def test_extra_page_detected(self):
        r=PdfReader(self.root/'base'/'resume.pdf');w=PdfWriter(clone_from=r);w.add_blank_page(width=612,height=792);path=self.root/'extra.pdf'
        with path.open('wb') as f:w.write(f)
        self.assertIn('page_count',self.check(path))
    def test_unembedded_font_detected(self):
        def mutate(r):
            for ref in r.pages[0]['/Resources']['/Font'].values():
                f=ref.get_object(); child=f['/DescendantFonts'][0].get_object() if '/DescendantFonts' in f else f
                desc=child['/FontDescriptor'].get_object()
                for key in ('/FontFile','/FontFile2','/FontFile3'):
                    if key in desc:del desc[key]
        self.assertIn('font_not_embedded',self.mutation('unembedded',mutate))
    def test_bad_unicode_detected(self):
        def mutate(r):
            for ref in r.pages[0]['/Resources']['/Font'].values():
                f=ref.get_object();old=f['/ToUnicode'].get_object().get_data()
                if b'0041' in old:
                    stream=DecodedStreamObject();stream.set_data(old.replace(b'0041',b'00a0'));f[NameObject('/ToUnicode')]=stream;return
            raise AssertionError('No A mapping in fixture font')
        self.assertIn('bad_unicode',self.mutation('unicode',mutate))
    def style(self,name,css):
        root=self.root/name;shutil.copytree(render.ROOT/'assets',root/'assets')
        with (root/'assets/resume.css').open('a') as f:f.write(css)
        with patch.object(render,'ROOT',root): return render.build(fixture('profile'),fixture('draft'),root/'output')['errors']
    def test_overflow(self): self.assertIn('overflow',self.style('overflow','li {width:1200px;}'))
    def test_overlap(self): self.assertIn('overlap',self.style('overlap','h2 {margin-top:-15pt;}'))
    def test_small_type(self): self.assertIn('typography',self.style('small','body {font-size:7pt;}'))
