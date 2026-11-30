"""UI 用例、配置和独立 Node 执行任务；与性能会话分开存储。"""
from __future__ import annotations

import asyncio
from contextlib import ExitStack, closing
import hashlib
import io
import json
import logging
import os
import re
import shutil
import signal
import sqlite3
import sys
import time
import uuid
import zipfile
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, StrictBool, StrictInt, model_validator

from .adb import list_devices
from .can_service import CanService
from .ui_images import DEFAULT_PROJECT, IMAGE_ID, MAX_PNG, PROJECT_ID, png_size
from .ui_navigation import NavigationStore
from .ui_metrics import step_metrics
from .ui_store import TERMINAL, UIStore
from .ui_stress import MAX_FAILURE_STEPS, UIStress
from .record_cleanup import stage_directory, restore_directory, finish_directory

ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / 'tools' / 'ui-test' / 'runner.mjs'
NAME = r'^[a-zA-Z0-9_-]{1,64}$'
VARIABLE = r'^[a-zA-Z0-9_]{1,64}$'
REFERENCE = re.compile(r'\$\{([a-zA-Z0-9_]+)\}')


class ExploreScope(BaseModel):
    model_config = ConfigDict(extra='forbid')
    allowedControls: list[str] = Field(default_factory=list, max_length=10)
    allowedNavigation: list[str] = Field(default_factory=list, max_length=100)
    allowedPackages: list[str] = Field(default_factory=lambda: ['com.android.settings'], min_length=1, max_length=10)
    maxActions: int = Field(default=20, ge=2, le=100)
    maxDepth: int = Field(default=2, ge=0, le=5)
    maxPages: int = Field(default=10, ge=1, le=50)
    autoNavigation: bool = False
    visualAssertion: str = Field(default='', max_length=2000)


class Selector(BaseModel):
    model_config = ConfigDict(extra='forbid')
    package: str = Field(default='', max_length=200)
    className: str = Field(default='', max_length=200)
    resourceId: str = Field(default='', max_length=500)
    label: str = Field(default='', max_length=2000)
    xpath: str = Field(default='', max_length=1600, pattern=r'^(?:/hierarchy(?:/node\[[1-9][0-9]{0,4}\])+)?$')
    treeSource: Literal['', 'adb', 'uiautomator2'] = ''


class TapCoordinates(BaseModel):
    model_config = ConfigDict(extra='forbid')
    x: int = Field(ge=0, le=32767, strict=True)
    y: int = Field(ge=0, le=32767, strict=True)


class SwipeCoordinates(BaseModel):
    model_config = ConfigDict(extra='forbid')
    startX: int = Field(ge=0, le=32767, strict=True)
    startY: int = Field(ge=0, le=32767, strict=True)
    endX: int = Field(ge=0, le=32767, strict=True)
    endY: int = Field(ge=0, le=32767, strict=True)
    durationMs: int = Field(default=300, ge=1, le=10000, strict=True)


class DelayOptions(BaseModel):
    model_config = ConfigDict(extra='forbid')
    durationMs: int = Field(ge=1, le=300000, strict=True)


class ElementCheck(BaseModel):
    model_config = ConfigDict(extra='forbid')
    expected: Literal['exists', 'absent', 'enabled', 'disabled', 'checked', 'unchecked'] = 'exists'


class ImageRegion(BaseModel):
    model_config = ConfigDict(extra='forbid')
    left: int = Field(ge=0, le=32767, strict=True)
    top: int = Field(ge=0, le=32767, strict=True)
    right: int = Field(ge=0, le=32767, strict=True)
    bottom: int = Field(ge=0, le=32767, strict=True)

    @model_validator(mode='after')
    def validate_corners(self):
        if self.left >= self.right or self.top >= self.bottom:
            raise ValueError('ROI 右下角必须在左上角的右下方')
        return self


class ImageCheck(BaseModel):
    model_config = ConfigDict(extra='forbid')
    baselineId: str = Field(pattern=r'^[a-f0-9]{64}$')
    baselineProjectId: str | None = Field(default=None, pattern=PROJECT_ID)
    minSimilarity: float = Field(default=99, ge=0, le=100)
    pixelTolerance: int = Field(default=16, ge=0, le=255, strict=True)
    colorMode: Literal['grayscale', 'color'] = 'grayscale'
    expected: Literal['exists', 'absent'] = 'exists'
    mode: Literal['screen', 'element', 'roi'] = 'screen'
    roi: ImageRegion | None = None

    @model_validator(mode='after')
    def validate_region(self):
        if (self.mode == 'roi') != (self.roi is not None):
            raise ValueError('ROI 模式需要填写截图区域的四个坐标')
        return self


class ScreenshotOptions(BaseModel):
    model_config = ConfigDict(extra='forbid')
    captureName: str = Field(default='', max_length=100)
    mode: Literal['screen', 'roi'] = 'screen'
    roi: ImageRegion | None = None

    @model_validator(mode='after')
    def validate_region(self):
        if (self.mode == 'roi') != (self.roi is not None):
            raise ValueError('ROI 模式需要填写截图区域的四个坐标')
        return self


class LoopOptions(BaseModel):
    model_config = ConfigDict(extra='forbid')
    count: int = Field(ge=1, le=100, strict=True)
    indexVariable: str | None = Field(default=None, pattern=VARIABLE)


class VariableCheck(BaseModel):
    model_config = ConfigDict(extra='forbid')
    variable: str = Field(pattern=VARIABLE)
    operator: Literal['eq', 'ne', 'gt', 'gte', 'lt', 'lte'] = 'eq'
    expectedValue: str = Field(default='', max_length=8000)


class ScreenshotCheck(BaseModel):
    model_config = ConfigDict(extra='forbid')
    firstStepId: str | None = Field(default=None, pattern=NAME)
    secondStepId: str | None = Field(default=None, pattern=NAME)
    firstVariable: str | None = Field(default=None, pattern=VARIABLE)
    secondVariable: str | None = Field(default=None, pattern=VARIABLE)
    relation: Literal['same', 'different'] = 'same'
    minSimilarity: float = Field(default=100, ge=0, le=100)
    pixelTolerance: int = Field(default=0, ge=0, le=255, strict=True)

    @model_validator(mode='after')
    def validate_pair(self):
        first = (self.firstStepId, self.firstVariable)
        second = (self.secondStepId, self.secondVariable)
        if any(sum(value is not None for value in source) != 1 for source in (first, second)):
            raise ValueError('每张对比图须选择截图步骤或图片变量')
        if first == second:
            raise ValueError('请选择两个不同的图片来源')
        return self


class VariableAssignment(BaseModel):
    model_config = ConfigDict(extra='forbid')
    variable: str = Field(pattern=VARIABLE)
    valueType: Literal['boolean', 'number', 'image']
    booleanValue: StrictBool | None = None
    numberValue: FiniteFloat | None = Field(default=None, strict=True)
    sourceStepId: str | None = Field(default=None, pattern=NAME)
    baselineId: str | None = Field(default=None, pattern=r'^[a-f0-9]{64}$')

    @model_validator(mode='after')
    def validate_value(self):
        values = {
            'boolean': self.booleanValue is not None,
            'number': self.numberValue is not None,
            'image': (self.sourceStepId is not None) != (self.baselineId is not None),
        }
        if sum(value is not None for value in (
                self.booleanValue, self.numberValue, self.sourceStepId, self.baselineId)) != 1 or not values[self.valueType]:
            raise ValueError('请为所选变量类型填写一个值')
        return self


class CanTarget(BaseModel):
    model_config = ConfigDict(extra='forbid')
    dbcKey: str = Field(pattern=r'^[a-f0-9]{64}$')
    channel: int = Field(ge=0, le=1, strict=True)
    message: str = Field(min_length=1, max_length=512)


class RawCanValue(BaseModel):
    model_config = ConfigDict(extra='forbid')
    raw: StrictInt


class CanSendOptions(CanTarget):
    signals: dict[str, StrictInt | FiniteFloat | RawCanValue] = Field(min_length=1)
    cycleMs: int | None = Field(default=None, ge=1, strict=True)

    @model_validator(mode='before')
    @classmethod
    def numeric_values(cls, data):
        if isinstance(data, dict) and isinstance(data.get('signals'), dict):
            if any(type(value) not in (int, float, dict) for value in data['signals'].values()):
                raise ValueError('CAN 信号值必须为数值或 DBC 枚举')
        return data


CAN_STEPS = {'can_send_once', 'can_send_loop', 'can_stop'}
DEVICE_FREE_STEPS = CAN_STEPS | {'delay', 'for', 'else', 'assign', 'variable_assert', 'screenshot_assert'}
CONDITION_TYPES = {'assert', 'element_assert', 'image_assert', 'screenshot_assert', 'variable_assert'}
CAPTURE_TYPES = {'screenshot', 'element_screenshot'}
STEP_OPTIONS = {
    'assign': VariableAssignment,
    'delay': DelayOptions,
    'for': LoopOptions,
    'variable_assert': VariableCheck,
    'adb_tap': TapCoordinates,
    'adb_swipe': SwipeCoordinates,
    'element_assert': ElementCheck,
    'image_assert': ImageCheck,
    'screenshot': ScreenshotOptions,
    'element_screenshot': ScreenshotOptions,
    'screenshot_assert': ScreenshotCheck,
    'can_send_once': CanSendOptions,
    'can_send_loop': CanSendOptions,
    'can_stop': CanTarget,
}


class Step(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: str = Field(pattern=NAME)
    name: str = Field(default='', max_length=120)
    type: Literal['action', 'tap', 'input', 'wait', 'delay', 'assert', 'screenshot', 'explore', 'scan', 'settings', 'back',
                  'adb_tap', 'adb_swipe', 'element_assert', 'image_assert', 'screenshot_assert',
                  'if', 'else', 'for', 'assign', 'variable_assert', 'element_screenshot',
                  'can_send_once', 'can_send_loop', 'can_stop']
    prompt: str = Field(min_length=1, max_length=8000)
    value: str = Field(default='', max_length=8000)
    timeoutMs: int = Field(default=60000, ge=1000, le=300000)
    enabled: bool = True
    onFailure: Literal['stop', 'continue'] = 'stop'
    exploration: ExploreScope | None = None
    selector: Selector | None = None
    options: (DelayOptions | TapCoordinates | SwipeCoordinates | ElementCheck | ImageCheck | ScreenshotOptions |
              ScreenshotCheck | LoopOptions | VariableCheck | VariableAssignment | CanSendOptions | CanTarget | None) = None
    parentId: str | None = Field(default=None, pattern=NAME)
    branch: Literal['else'] | None = None
    condition: Step | None = None

    @model_validator(mode='after')
    def validate_step(self):
        element_image = isinstance(self.options, ImageCheck) and self.options.mode == 'element'
        if self.selector and (not (self.type in {'tap', 'element_assert', 'element_screenshot'} or element_image)
                              or not any(v.strip() for v in self.selector.model_dump(exclude={'treeSource'}).values())):
            raise ValueError('结构定位条件不能为空且须适用于该步骤')
        if (self.type in {'element_assert', 'element_screenshot'} or element_image) and self.selector is None:
            raise ValueError('请至少填写一个元素定位条件')
        options_model = STEP_OPTIONS.get(self.type)
        legacy_screenshot = self.type == 'screenshot' and self.options is None
        if options_model and not legacy_screenshot and not isinstance(self.options, options_model):
            raise ValueError('步骤缺少对应的参数')
        if self.type == 'element_screenshot' and self.options.mode != 'screen':
            raise ValueError('元素截图使用所选元素的范围')
        if self.type == 'if':
            if (self.condition is None or self.condition.type not in CONDITION_TYPES
                    or self.condition.parentId or self.condition.branch or not self.condition.prompt.strip()):
                raise ValueError('If 需要有效的布尔判断条件')
        elif self.condition is not None:
            raise ValueError('仅 If 步骤可以配置判断条件')
        if self.type == 'can_stop' and isinstance(self.options, CanSendOptions):
            raise ValueError('停止发送只需要 DBC、通道和报文')
        if not options_model and self.options is not None:
            raise ValueError('该步骤类型不使用结构化参数')
        if self.type in {'explore', 'scan'}:
            if not self.exploration or any(not name.strip() or len(name) > 200 for name in self.exploration.allowedControls):
                raise ValueError('探索步骤需要有效的范围配置')
            if len(set(self.exploration.allowedControls)) != len(self.exploration.allowedControls):
                raise ValueError('探索开关名称不可重复')
            if self.type == 'scan' and (self.exploration.allowedControls or self.exploration.visualAssertion):
                raise ValueError('结构扫描不能操作开关或调用模型断言')
        return self


class Parameter(BaseModel):
    model_config = ConfigDict(extra='forbid')
    name: str = Field(pattern=VARIABLE)
    secret: bool = False
    default: str = Field(default='', max_length=8000)


class TestCase(BaseModel):
    model_config = ConfigDict(extra='forbid')
    schemaVersion: Literal[1] = 1
    id: str = Field(default_factory=lambda: uuid.uuid4().hex, pattern=NAME)
    version: int = Field(default=1, ge=1)
    name: str = Field(min_length=1, max_length=160)
    group: str = Field(default='', max_length=100)
    projectId: str = Field(default=DEFAULT_PROJECT, pattern=PROJECT_ID)
    tags: list[str] = Field(default_factory=list, max_length=20)
    parameters: list[Parameter] = Field(default_factory=list, max_length=50)
    steps: list[Step] = Field(min_length=1, max_length=200)

    @model_validator(mode='after')
    def validate_steps(self):
        if sum(step.type != 'else' for step in self.steps) > 100:
            raise ValueError('用例最多包含 100 个步骤，Else 分支块单独计数')
        if not self.name.strip() or any(not s.prompt.strip() for s in self.steps):
            raise ValueError('名称和步骤描述不能为空白')
        if len({s.id for s in self.steps}) != len(self.steps):
            raise ValueError('步骤 ID 不可重复')
        names = {p.name for p in self.parameters}
        if len(names) != len(self.parameters):
            raise ValueError('参数名不可重复')
        if any(p.secret and p.default for p in self.parameters):
            raise ValueError('敏感参数不可保存默认值，请在执行时输入')
        seen = {}
        paths = {}
        groups = {}
        for index, step in enumerate(self.steps, start=1):
            parent = seen.get(step.parentId)
            if (step.parentId and (not parent or parent.type not in {'if', 'else', 'for'})) or (
                    step.branch and (not parent or parent.type != 'if')):
                raise ValueError(f'第 {index} 步的分支或循环归属无效')
            if step.type == 'else' and (not parent or parent.type != 'if' or step.branch != 'else'):
                raise ValueError(f'第 {index} 步的 Else 必须归属于 If')
            scope = (*paths[parent.id], (parent.id, step.branch)) if parent else ()
            seen[step.id] = step
            paths[step.id] = scope
            groups.setdefault((step.parentId, step.branch), []).append(step.id)

        for (_, branch), step_ids in groups.items():
            if branch == 'else' and len(step_ids) > 1 and any(seen[step_id].type == 'else' for step_id in step_ids):
                raise ValueError('每个 If 只能有一个 Else 步骤块')

        def ordered(parent=None, branch=None):
            for step_id in groups.get((parent, branch), []):
                yield step_id
                yield from ordered(step_id)
                yield from ordered(step_id, 'else')

        if list(ordered()) != [step.id for step in self.steps]:
            raise ValueError('分支和循环的子步骤须连续排列，且 If 分支位于 Else 之前')

        entries = {}
        enabled_ids = {step.id for step in self.enabled_steps()}

        def walk(parent=None, branch=None, incoming=None):
            assigned = dict(incoming or {})
            for step_id in groups.get((parent, branch), []):
                step = seen[step_id]
                entries[step_id] = assigned.copy()
                if step.type == 'if':
                    yes = walk(step_id, incoming=assigned)
                    no = walk(step_id, 'else', assigned)
                    assigned = {name: kind if no[name] == kind else 'mixed'
                                for name, kind in yes.items() if name in no}
                elif step.type in {'else', 'for'}:
                    assigned = walk(step_id, incoming=assigned)
                elif step_id in enabled_ids and isinstance(step.options, VariableAssignment):
                    assigned[step.options.variable] = step.options.valueType
            return assigned

        walk()
        visible_names = {}
        captured = {}
        for index, step in enumerate(self.steps, start=1):
            scope = paths[step.id]
            scoped = visible_names[step.parentId] if step.parentId else names
            assigned = entries[step.id]
            available = scoped | assigned.keys()
            effective = step.id in enabled_ids
            for operation in (step, step.condition) if step.condition else (step,):
                references = set(REFERENCE.findall(operation.prompt + ' ' + operation.value))
                if isinstance(operation.options, VariableCheck):
                    references.add(operation.options.variable)
                    references.update(REFERENCE.findall(operation.options.expectedValue))
                if references - available:
                    raise ValueError(f'第 {index} 步引用了未声明或不可见的变量')
                if effective:
                    options = operation.options
                    sources = ()
                    if isinstance(options, ScreenshotCheck):
                        sources = (options.firstStepId, options.secondStepId)
                        if any(name and assigned.get(name) != 'image'
                               for name in (options.firstVariable, options.secondVariable)):
                            raise ValueError(f'第 {index} 步引用的图片变量须在前面赋值')
                    elif isinstance(options, VariableAssignment):
                        sources = (options.sourceStepId,)
                    for source in filter(None, sources):
                        source_scope = captured.get(source)
                        if source_scope is None or source_scope != scope[:len(source_scope)]:
                            raise ValueError(f'第 {index} 步只能引用前面已启用的截图步骤，且须位于当前分支或外层')
            if effective:
                if step.type in CAPTURE_TYPES:
                    captured[step.id] = scope
                if isinstance(step.options, VariableAssignment):
                    if step.options.variable in scoped - names:
                        raise ValueError(f'第 {index} 步不能给循环索引变量赋值')
            loop_variable = step.options.indexVariable if isinstance(step.options, LoopOptions) else None
            if loop_variable and loop_variable in available:
                raise ValueError(f'第 {index} 步的循环变量与现有变量重名')
            visible_names[step.id] = scoped | {loop_variable} if loop_variable else scoped
        return self

    def enabled_steps(self):
        enabled_ids = set()
        for step in self.steps:
            if step.enabled and (step.parentId is None or step.parentId in enabled_ids):
                enabled_ids.add(step.id)
                yield step


class RunRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    serial: str = Field(pattern=r'^[a-zA-Z0-9._:-]{0,128}$')
    testCase: TestCase
    parameters: dict[str, str] = Field(default_factory=dict, max_length=50)
    timeoutSeconds: int = Field(default=900, ge=10, le=3600)


class StressRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    serial: str = Field(default='', pattern=r'^[a-zA-Z0-9._:-]{0,128}$')
    caseId: str = Field(pattern=NAME)
    repetitions: int = Field(ge=1, le=2000, strict=True)
    stopOnFailure: bool = False
    parameters: dict[str, str] = Field(default_factory=dict, max_length=50)
    timeoutSeconds: int = Field(default=900, ge=10, le=3600)


class Settings(BaseModel):
    model_config = ConfigDict(extra='forbid')
    baseUrl: str = 'https://api.deepseek.com'
    model: str = Field(default='deepseek-flash', min_length=1, max_length=128)
    family: str = Field(default='deepseek', min_length=1, max_length=64)
    reportRoot: str = Field(default='', max_length=1024)
    apiKey: str | None = Field(default=None, max_length=4096)

    @model_validator(mode='after')
    def validate_url(self):
        from urllib.parse import urlsplit
        url = urlsplit(self.baseUrl)
        if url.scheme not in {'http', 'https'} or not url.hostname or url.username or url.password or url.query or url.fragment:
            raise ValueError('模型接口必须是无凭据、无查询参数的 HTTP(S) 地址')
        return self


def draft_from_run(run: dict, events: list[dict]) -> dict:
    """只展开有语义定位信息的已完成动作；不把坐标或失败动作伪装成稳定脚本。"""
    result = json.loads(json.dumps(run['testCase']))
    result.update(id=uuid.uuid4().hex, version=1, name=f"{result['name']} · 执行草稿"[:160])
    for parameter in result.get('parameters', []):
        if not parameter['secret']:
            parameter['default'] = run.get('parameters', {}).get(parameter['name'], parameter['default'])
    steps, warnings = [], []
    new_ids = {step['id']: uuid.uuid4().hex for step in result['steps']}
    for original in result['steps']:
        if original['type'] == 'explore' and not original.get('parentId'):
            observations = [e for e in events if e.get('type') == 'exploration' and e.get('stepId') == original['id']]
            controls = list(dict.fromkeys(e.get('control') for e in observations if e.get('control')))
            regression = []
            for control in controls:
                history = [e for e in observations if e.get('control') == control]
                began = next((e for e in history if e.get('state') == 'running' and isinstance(e.get('original'), bool)), None)
                if not began or not any(e.get('state') == 'passed' for e in history) or history[-1].get('state') != 'restored':
                    continue
                initial = '开启' if began['original'] else '关闭'
                opposite = '关闭' if began['original'] else '开启'
                for kind, prompt in [('assert', f'“{control}”开关处于{initial}状态'), ('tap', f'完整标签为“{control}”的开关本身'), ('assert', f'“{control}”开关处于{opposite}状态'), ('tap', f'完整标签为“{control}”的开关本身'), ('assert', f'“{control}”开关处于{initial}状态')]:
                    regression.append({**original, 'id': uuid.uuid4().hex, 'type': kind, 'prompt': prompt, 'exploration': None})
            if regression and len(steps) + len(regression) + len(result['steps']) <= 100:
                steps.extend(regression)
                warnings.append('探索已转为回归步骤；请核对初始状态断言和恢复步骤。未验证成功的控件不纳入草稿。')
                continue
        actions = [e for e in events if e.get('type') == 'action' and e.get('stepId') == original['id']]
        converted = []
        for action in actions:
            target = action.get('target', '').strip()
            if action.get('action') == 'Tap' and target:
                converted.append({**original, 'id': uuid.uuid4().hex, 'type': 'tap', 'prompt': target, 'value': ''})
            else:
                converted = []
                break
        # A partially failed action may have performed only half the intended work.
        completed = any(e.get('type') == 'step' and e.get('stepId') == original['id'] and e.get('state') == 'passed' for e in events)
        if (original['type'] == 'action' and not original.get('parentId') and converted and completed
                and len(steps) + len(converted) + len(result['steps']) <= 100):
            steps.extend(converted)
        else:
            step = {**original, 'id': new_ids[original['id']]}
            if step.get('parentId'):
                step['parentId'] = new_ids[step['parentId']]
            operation = step.get('condition') or step
            if step.get('condition'):
                operation['id'] = step['id']
            if operation['type'] in {'screenshot_assert', 'assign'}:
                options = operation['options']
                operation['options'] = {**options, **{
                    key: new_ids.get(options[key], options[key])
                    for key in ('firstStepId', 'secondStepId', 'sourceStepId') if options.get(key)
                }}
            steps.append(step)
            if original['type'] == 'action':
                warnings.append('部分动作缺少完整语义定位或未完成，保留了原自然语言步骤，请检查前置页面。')
    result['steps'] = steps
    return {'testCase': TestCase.model_validate(result).model_dump(), 'warnings': list(dict.fromkeys(warnings))}


class UIManager:
    def __init__(self, root: Path, monitor=None, can: CanService | None = None):
        self.store = UIStore(root)
        self.navigation = NavigationStore(root)
        self.monitor = monitor
        self.can = can
        self.tasks: dict[str, asyncio.Task] = {}
        self.processes: dict[str, asyncio.subprocess.Process] = {}
        self.cancelled: set[str] = set()
        self.lock = asyncio.Lock()
        self.device_locks: dict[str, asyncio.Lock] = {}
        self.external_busy: dict[str, str] = {}
        self.store.recover()
        self.stress = UIStress(self)

    def device_lock(self, serial):
        return self.device_locks.setdefault(serial, asyncio.Lock())

    def has_active_device(self, serial):
        return serial in self.external_busy or any(self.store.get('runs', key)['serial'] == serial for key in self.tasks)

    def link_performance(self, serial, session_id):
        for key in self.tasks:
            run = self.store.get('runs', key)
            if run['serial'] == serial:
                run['performanceSessionId'] = run.get('performanceSessionId') or session_id
                self.store.put('runs', run)
                self.store.event(key, {'type': 'performance', 'time': int(time.time() * 1000), 'sessionId': session_id})

    def settings(self, public=True):
        path = self.store.root / 'settings.json'
        data = Settings().model_dump()
        if path.exists():
            data.update(json.loads(path.read_text()))
        if public:
            key = data.pop('apiKey', None)
            data['hasKey'] = bool(key or os.environ.get('MIDSCENE_MODEL_API_KEY'))
            data['envFileExists'] = (RUNNER.parent / '.env').exists()
        return data

    def save_settings(self, value: Settings):
        data = value.model_dump()
        if value.apiKey is None:
            data['apiKey'] = self.settings(False).get('apiKey')
        directory = Path(value.reportRoot).expanduser() if value.reportRoot else self.store.root / 'runs'
        if not directory.is_absolute():
            raise ValueError('报告路径必须为主机上的绝对路径')
        directory.mkdir(parents=True, exist_ok=True)
        probe = directory / f'.write-test-{uuid.uuid4().hex}'
        try:
            probe.write_text('')
        finally:
            probe.unlink(missing_ok=True)
        data['reportRoot'] = str(directory.resolve())
        path = self.store.root / 'settings.json'
        temp = path.with_suffix('.tmp')
        fd = os.open(temp, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
        with os.fdopen(fd, 'w') as file:
            json.dump(data, file)
        os.replace(temp, path)
        return self.settings()

    def environment(self):
        env = os.environ.copy()
        settings = self.settings(False)
        for name, field in [('MIDSCENE_MODEL_BASE_URL', 'baseUrl'), ('MIDSCENE_MODEL_NAME', 'model'), ('MIDSCENE_MODEL_FAMILY', 'family'), ('MIDSCENE_MODEL_API_KEY', 'apiKey')]:
            if settings.get(field):
                env[name] = settings[field]
        return env

    def run_target(self, request):
        enabled = list(request.testCase.enabled_steps())
        can_steps = {step.id: (step.type, step.options.model_dump())
                     for step in enabled if step.type in CAN_STEPS}
        return (request.serial if self.requires_device(request.testCase) else ''), can_steps

    async def prepare_run(self, request, serial, can_steps):
        if self.has_active_device(serial):
            raise ValueError('该设备已有 UI 测试运行中' if serial else '已有本机用例运行中')
        if serial or self.requires_device(request.testCase):
            if not serial:
                raise ValueError('请为此用例选择目标设备')
            devices = await list_devices()
            if not any(d.serial == serial and d.state == 'device' for d in devices):
                raise ValueError('指定设备未连接或未授权')
        can_session = None
        if can_steps:
            if self.can is None:
                raise ValueError('总线服务不可用')
            can_session = await asyncio.to_thread(self.can.prepare_ui_run, can_steps.values())
        parameters = {p.name: p.default for p in request.testCase.parameters}
        if set(request.parameters) - set(parameters):
            raise ValueError('存在未声明的执行参数')
        parameters.update(request.parameters)
        if any(p.secret and not parameters[p.name] for p in request.testCase.parameters):
            raise ValueError('请填写敏感参数')
        if any(len(v) > 8000 for v in parameters.values()):
            raise ValueError('参数值过长')
        return self.store.validate_baselines(request.testCase), parameters, can_session

    @staticmethod
    def requires_device(test_case):
        enabled = list(test_case.enabled_steps())
        return not enabled or any((step.condition or step).type not in DEVICE_FREE_STEPS for step in enabled)

    def make_job(self, request, serial, parameters, baselines, output, sensitive, *, compact=False):
        baseline_dir = output / '.baselines'
        snapshots = {}
        for key, original in baselines.items():
            snapshot = baseline_dir / f'{key}.png'
            snapshot.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(original, snapshot)
            snapshots[key] = str(snapshot.resolve())
        job = {'serial': serial, 'testCase': request.testCase.model_dump(),
               'parameters': parameters, 'outputDir': str(output.resolve()), 'sensitive': sensitive,
               'timeoutSeconds': request.timeoutSeconds, 'baselineDir': str(baseline_dir.resolve()),
               'baselineFiles': snapshots, 'pythonExecutable': sys.executable}
        if compact:
            job['compactReport'] = True
        if serial and not sensitive:
            try:
                job['navigation'] = self.navigation.load(serial)
            except (ValueError, OSError, sqlite3.Error):
                pass
        return job

    async def start(self, request: RunRequest):
        serial, can_steps = self.run_target(request)
        async with self.lock, self.device_lock(serial):
            baselines, parameters, can_session = await self.prepare_run(request, serial, can_steps)
            run_id = uuid.uuid4().hex
            settings = self.settings()
            output = (Path(settings['reportRoot']) if settings['reportRoot'] else self.store.root / 'runs') / run_id
            output.mkdir(parents=True)
            sensitive = any(p.secret for p in request.testCase.parameters)
            try:
                job = self.make_job(request, serial, parameters, baselines, output, sensitive)
            except OSError:
                shutil.rmtree(output, ignore_errors=True)
                raise
            performance_id = None
            if self.monitor and serial:
                for runtime in self.monitor.active.values():
                    if runtime.request.serial == serial:
                        performance_id = runtime.session_id
                        runtime.preserve_device_logs = True
            run = {
                'id': run_id, 'serial': serial, 'state': 'queued',
                'createdAt': int(time.time() * 1000), 'endedAt': None,
                'testCase': request.testCase.model_dump(), 'performanceSessionId': performance_id,
                'outputDir': str(output.resolve()), 'report': None,
                'model': settings['model'], 'sensitive': any(p.secret for p in request.testCase.parameters),
                'parameters': {p.name: parameters[p.name] for p in request.testCase.parameters if not p.secret},
                'kind': 'scan' if any(s.type == 'scan' for s in request.testCase.steps) else 'test',
            }
            self.store.put('runs', run)
            self.tasks[run_id] = asyncio.create_task(
                self.execute(run_id, job, self.environment(), request.timeoutSeconds, can_steps, can_session))
            return run

    async def terminate(self, process):
        if process.returncode is not None and os.name != 'posix':
            return
        try:
            if os.name == 'posix':
                os.killpg(process.pid, signal.SIGTERM)
            else:
                killer = await asyncio.create_subprocess_exec('taskkill', '/PID', str(process.pid), '/T', '/F', stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
                await killer.wait()
            await asyncio.wait_for(process.wait(), 3)
        except (ProcessLookupError, asyncio.TimeoutError):
            try:
                if os.name == 'posix':
                    os.killpg(process.pid, signal.SIGKILL)
                else:
                    process.kill()
            except ProcessLookupError:
                pass
            await process.wait()
        finally:
            # The worker may have exited on its own deadline while ADB children
            # are still alive. Terminate its process group even in that case.
            if os.name == 'posix':
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

    async def execute(self, run_id, job, env, timeout, can_steps, can_session):
        try:
            await self._execute_run(run_id, job, env, timeout, can_steps, can_session)
        finally:
            self.processes.pop(run_id, None)
            self.tasks.pop(run_id, None)
            self.cancelled.discard(run_id)

    async def _execute_run(self, run_id, job, env, timeout, can_steps, can_session, *, summary=None):
        run, collect = summary if summary is not None else (self.store.get('runs', run_id), None)
        controls = {}
        process = None
        owned = {}
        pending_can_step = None
        try:
            if run_id in self.cancelled:
                return
            args = ['--ipc'] if can_steps else []
            process = await asyncio.create_subprocess_exec('node', str(RUNNER), *args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, env=env, start_new_session=os.name == 'posix', limit=1024 * 1024)
            self.processes[run_id] = process
            if run_id in self.cancelled:
                await self.terminate(process)
                return
            run['state'] = 'running'
            if collect is None:
                self.store.put('runs', run)
            async with asyncio.timeout(timeout):
                process.stdin.write((json.dumps(job) + '\n').encode())
                await process.stdin.drain()
                if not can_steps:
                    process.stdin.close()
                async for line in process.stdout:
                    try:
                        event = json.loads(line)
                    except (ValueError, UnicodeDecodeError):
                        continue
                    if not isinstance(event, dict) or event.get('protocol') != 1:
                        continue
                    if event.get('type') == 'step' and event.get('state') == 'running':
                        pending_can_step = event.get('stepId')
                    if event.get('type') == 'can_request' and can_steps:
                        if run_id in self.cancelled:
                            break
                        step_id = event.get('stepId')
                        response = {'stepId': step_id, 'ok': False, 'message': 'CAN 步骤执行顺序无效'}
                        if isinstance(step_id, str) and step_id == pending_can_step and step_id in can_steps:
                            kind, options = can_steps[step_id]
                            pending_can_step = None
                            operation = asyncio.create_task(asyncio.to_thread(
                                self.can.execute_ui_step, kind, options, can_session, owned))
                            try:
                                message = await asyncio.shield(operation)
                                response.update(ok=True, message=message)
                            except asyncio.CancelledError:
                                await asyncio.gather(operation, return_exceptions=True)
                                raise
                            except (ValueError, RuntimeError, OSError) as exc:
                                response['message'] = str(exc)
                            except Exception:
                                response['message'] = 'CAN 操作失败，请检查总线设备状态'
                        process.stdin.write((json.dumps(response) + '\n').encode())
                        await process.stdin.drain()
                        continue
                    if event.get('type') == 'navigation_update':
                        if not run['sensitive']:
                            try:
                                self.navigation.save(run['serial'], event.get('knowledge'))
                            except (ValueError, OSError, sqlite3.Error):
                                pass
                        continue
                    if collect is not None and event.get('type') == 'exploration' and event.get('control'):
                        controls[event['control']] = event
                    if collect is None:
                        self.store.event(run_id, event)
                    else:
                        collect(event)
                    if event.get('type') == 'finished' and event.get('state') in TERMINAL:
                        run['state'] = event['state']
                        run['report'] = event.get('report')
                        run['message'] = event.get('message')
                code = await process.wait()
                if run['state'] not in TERMINAL or (code != 0 and run['state'] == 'passed'):
                    run.update(state='error', message='执行进程异常退出')
        except asyncio.TimeoutError:
            run.update(state='error', message='任务达到总超时，已终止执行进程')
        except asyncio.CancelledError:
            run.update(state='interrupted', message='后端关闭，任务中断')
        except Exception:
            run.update(state='error', message='无法执行 UI 任务，请检查 Node.js、依赖和本机配置')
        finally:
            if process:
                if not process.stdin.is_closing():
                    process.stdin.close()
                await self.terminate(process)
            if run_id in self.cancelled:
                run['state'] = 'cancelled'
            if run['state'] not in TERMINAL:
                run['state'] = 'interrupted'
            if collect is None:
                try:
                    for event in self.store.events(run_id):
                        if event.get('type') == 'exploration' and event.get('control'):
                            controls[event['control']] = event
                except (OSError, sqlite3.Error, ValueError):
                    logging.getLogger(__name__).exception("Could not read final UI events for %s", run_id)
                    if run['state'] != 'cancelled':
                        run['state'] = 'error'
                    run['message'] = '无法读取执行事件，请检查运行记录与设备状态'
            pending = [name for name, event in controls.items() if event.get('state') in {'running', 'passed', 'failed', 'needs_review'}]
            if pending:
                run['message'] = '探索控件未确认恢复，请检查：' + '、'.join(pending)
                if collect is not None and run['state'] not in {'cancelled', 'interrupted'}:
                    run['state'] = 'error'
            if owned:
                errors = await asyncio.to_thread(self.can.stop_ui_sends, can_session, owned)
                if errors:
                    if run['state'] != 'cancelled':
                        run['state'] = 'error'
                    run['message'] = '部分循环发送停止失败，请检查总线任务：' + '；'.join(errors)
            run['endedAt'] = int(time.time() * 1000)
            if collect is None:
                run['performanceSessionId'] = self.store.get('runs', run_id).get('performanceSessionId')
                self.store.put('runs', run)
                self.store.event(run_id, {'type': 'task_end', 'state': run['state'], 'time': run['endedAt'], 'message': run.get('message')})

    async def cancel(self, run_id):
        self.store.get('runs', run_id)
        task = self.tasks.get(run_id)
        if task:
            self.cancelled.add(run_id)
            process = self.processes.get(run_id)
            if process:
                await self.terminate(process)
            await task
        return self.store.get('runs', run_id)

    async def close(self):
        await self.stress.close()
        pending = list(self.tasks)
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for key in pending:
            run = self.store.get('runs', key)
            if run['state'] not in TERMINAL:
                run.update(state='interrupted', endedAt=int(time.time() * 1000))
                self.store.put('runs', run)
            self.tasks.pop(key, None)


router = APIRouter(prefix='/api/ui')


def manager(request: Request) -> UIManager:
    return request.app.state.ui


def get_run(request, run_id):
    try:
        return manager(request).store.get('runs', run_id)
    except KeyError:
        raise HTTPException(404, '未找到任务')


@router.get('/settings')
async def settings_get(request: Request):
    return manager(request).settings()


@router.post('/settings')
async def settings_save(value: Settings, request: Request):
    try:
        return manager(request).save_settings(value)
    except (ValueError, OSError) as error:
        raise HTTPException(400, '配置无效或报告目录不可写') from error


@router.get('/doctor')
async def doctor(request: Request):
    try:
        process = await asyncio.create_subprocess_exec('node', str(RUNNER.parent / 'doctor.mjs'), env=manager(request).environment(), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        try:
            output, _ = await asyncio.wait_for(process.communicate(), 25)
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()
            raise HTTPException(504, '环境检查超时')
        return json.loads(output)
    except (OSError, ValueError):
        raise HTTPException(503, '环境检查失败，请检查 Node.js')


@router.get('/cases')
async def cases_list(request: Request):
    return manager(request).store.all('cases')


class ProjectName(BaseModel):
    name: str = Field(min_length=1, max_length=100)


@router.get('/projects')
def ui_projects(request: Request):
    return manager(request).store.images.projects()


@router.post('/projects', status_code=201)
def create_ui_project(value: ProjectName, request: Request):
    try:
        return manager(request).store.images.create_project(value.name)
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@router.post('/projects/{project_id}/delete')
async def delete_ui_project(project_id: str, request: Request):
    service = manager(request)
    store = service.store
    if project_id == DEFAULT_PROJECT:
        raise HTTPException(400, '默认项目用于存放历史数据，不能删除')
    async with service.lock:
        try:
            store.images.require_project(project_id)
        except ValueError as error:
            raise HTTPException(404, str(error)) from error
        monitor = getattr(request.app.state, 'manager', None)
        monkey = getattr(request.app.state, 'monkey', None)
        qnx = getattr(request.app.state, 'qnx', None)
        if monitor and any(runtime.request.project_id == project_id for runtime in monitor.active.values()):
            raise HTTPException(409, '项目的性能测试正在运行，请等待运行结束后再删除')
        if monkey and any(runtime.config.project_id == project_id for runtime in monkey.active.values()):
            raise HTTPException(409, '项目的 Monkey 测试正在运行，请等待运行结束后再删除')
        if qnx and qnx.active_project == project_id:
            raise HTTPException(409, '项目的 QNX 性能测试正在运行，请先停止采集')
        if any(project_id in projects for projects in service.stress.projects.values()):
            raise HTTPException(409, '项目相关用例正在压测，请先停止压测')
        performance = monitor.store.list_sessions(limit=None, project_id=project_id) if monitor else []
        monkey_runs = []
        if monkey:
            with sqlite3.connect(monkey.store.index) as monkey_db:
                monkey_runs = [json.loads(row[0]) for row in monkey_db.execute(
                    "SELECT body FROM jobs WHERE COALESCE(json_extract(body,'$.project_id'),'default')=?", (project_id,))]
        staged_paths = []
        with ExitStack() as rollback, closing(store.connect()) as conn:
            if monkey:
                conn.execute('ATTACH DATABASE ? AS monkey_jobs', (str(monkey.store.index),))
            if qnx:
                conn.execute('ATTACH DATABASE ? AS qnx_runs', (str(qnx.path),))
            cases = [json.loads(row[0]) for row in conn.execute('SELECT body FROM cases')]
            runs = [json.loads(row[0]) for row in conn.execute('SELECT body FROM runs')]
            for run in runs:
                if run.get('id') in service.tasks:
                    case = run.get('testCase') or {}
                    operations = [step.get('condition') or step for step in case.get('steps', [])]
                    if case.get('projectId', DEFAULT_PROJECT) == project_id or any(
                        (step.get('options') or {}).get('baselineProjectId') == project_id for step in operations
                    ):
                        raise HTTPException(409, '项目相关用例正在运行，请等待运行结束后再删除')

            removed_runs = [run for run in runs if (run.get('testCase') or {}).get('projectId', DEFAULT_PROJECT) == project_id]
            directories = [store.images.root / project_id]
            directories.extend(service.stress.evidence_dir(batch['id'])
                               for batch in store.stress_batches(project_id, limit=-1))
            if monitor:
                directories.extend(monitor.store.data_root / session['dir_name'] for session in performance)
            if monkey:
                directories.extend(monkey.store.root / run['id'] for run in monkey_runs
                                   if re.fullmatch(r'[a-f0-9]{32}', run['id']))
            for run in removed_runs:
                run_id = run.get('id', '')
                path = Path(run.get('outputDir') or '')
                if re.fullmatch(r'[a-f0-9]{32}', run_id) and path.name == run_id:
                    directories.append(path)

            kept = [('cases', case, case) for case in cases if case.get('projectId', DEFAULT_PROJECT) != project_id]
            kept += [('runs', run, run.get('testCase') or {}) for run in runs if run not in removed_runs]
            shared_ids = set()
            for _, _, case in kept:
                for step in case.get('steps', []):
                    options = (step.get('condition') or step).get('options') or {}
                    if options.get('baselineProjectId') == project_id and options.get('baselineId'):
                        shared_ids.add(options['baselineId'])
            try:
                for image_id in shared_ids:
                    source = store.images.path(image_id, project_id)
                    target = store.images.path(image_id, DEFAULT_PROJECT)
                    if not source.is_file():
                        raise ValueError('其他项目引用的图片缺失，无法保留引用')
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if target.exists() and hashlib.sha256(source.read_bytes()).digest() != hashlib.sha256(target.read_bytes()).digest():
                        raise ValueError('共享图片与默认项目中的图片冲突')
                    if not target.exists():
                        temp = target.with_name(f'{uuid.uuid4().hex}.tmp')
                        try:
                            shutil.copyfile(source, temp)
                            temp.replace(target)
                            rollback.callback(target.unlink, missing_ok=True)
                        finally:
                            temp.unlink(missing_ok=True)
                    conn.execute('''INSERT OR IGNORE INTO ui_images (project_id,id,name,width,height,source,region)
                        SELECT ?,id,name,width,height,source,region FROM ui_images WHERE project_id=? AND id=?''',
                        (DEFAULT_PROJECT, project_id, image_id))
                for path in dict.fromkeys(directories):
                    staged = stage_directory(path)
                    if staged:
                        staged_paths.append(staged)
                        rollback.callback(restore_directory, staged)
                for table, body, case in kept:
                    changed = False
                    for step in case.get('steps', []):
                        options = (step.get('condition') or step).get('options') or {}
                        if options.get('baselineProjectId') == project_id and options.get('baselineId') in shared_ids:
                            options['baselineProjectId'] = DEFAULT_PROJECT
                            changed = True
                    if changed:
                        conn.execute(f'UPDATE {table} SET body=? WHERE id=?',
                                     (json.dumps(body, ensure_ascii=False), body['id']))
                for case in cases:
                    if case.get('projectId', DEFAULT_PROJECT) == project_id:
                        conn.execute('DELETE FROM cases WHERE id=?', (case['id'],))
                for run in removed_runs:
                    conn.execute('DELETE FROM events WHERE run_id=?', (run['id'],))
                    conn.execute('DELETE FROM runs WHERE id=?', (run['id'],))
                conn.execute('DELETE FROM ui_images WHERE project_id=?', (project_id,))
                conn.execute('DELETE FROM ui_projects WHERE id=?', (project_id,))
                conn.execute('DELETE FROM stress_rounds WHERE batch_id IN (SELECT id FROM stress_batches WHERE project_id=?)', (project_id,))
                conn.execute('DELETE FROM stress_batches WHERE project_id=?', (project_id,))
                if monkey:
                    conn.executemany('DELETE FROM monkey_jobs.jobs WHERE id=?', [(run['id'],) for run in monkey_runs])
                if qnx:
                    conn.execute('DELETE FROM qnx_runs.sample WHERE run_id IN (SELECT id FROM qnx_runs.run WHERE project_id=?)', (project_id,))
                    conn.execute('DELETE FROM qnx_runs.run WHERE project_id=?', (project_id,))
                conn.commit()
            except (OSError, ValueError, sqlite3.Error) as error:
                raise HTTPException(409, str(error)) from error
            rollback.pop_all()
        errors = [error for staged in staged_paths for error in finish_directory(staged)]
        return {'deleted': True, 'cleanupErrors': errors,
                'deletedRunIds': [run['id'] for run in removed_runs]}


@router.get('/projects/{project_id}/overview')
def ui_project_overview(project_id: str, request: Request):
    store = manager(request).store
    try:
        store.images.require_project(project_id)
    except ValueError as error:
        raise HTTPException(404, str(error)) from error
    case_count = 0
    elements = {}
    states = {}
    recent = []
    with store.connect() as conn:
        for (body,) in conn.execute('SELECT body FROM cases'):
            case = json.loads(body)
            if (case.get('projectId') or DEFAULT_PROJECT) != project_id:
                continue
            case_count += 1
            for step in case.get('steps', []):
                operation = step.get('condition') or step
                selector = {key: value for key, value in (operation.get('selector') or {}).items() if value}
                if selector:
                    key = json.dumps(selector, sort_keys=True, ensure_ascii=False)
                    elements.setdefault(key, {'selector': selector, 'caseName': case.get('name', '')})
        for (body,) in conn.execute('SELECT body FROM runs ORDER BY rowid DESC'):
            run = json.loads(body)
            test_case = run.get('testCase') or {}
            if (test_case.get('projectId') or DEFAULT_PROJECT) != project_id:
                continue
            state = run.get('state', 'unknown')
            states[state] = states.get(state, 0) + 1
            if len(recent) < 5:
                recent.append({'id': run.get('id'), 'name': test_case.get('name', ''),
                               'state': state, 'createdAt': run.get('createdAt')})
    images = store.images.list_images(project_id)
    monitor = getattr(request.app.state, 'manager', None)
    monkey = getattr(request.app.state, 'monkey', None)
    performance_count = len(monitor.store.list_sessions(limit=None, project_id=project_id)) if monitor else 0
    monkey_count = 0
    if monkey:
        with sqlite3.connect(monkey.store.index) as conn:
            monkey_count = conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE COALESCE(json_extract(body,'$.project_id'),'default')=?", (project_id,)).fetchone()[0]
    return {'caseCount': case_count, 'runCount': sum(states.values()), 'states': states,
            'recentRuns': recent, 'imageCount': len(images), 'images': images[:6],
            'elementCount': len(elements), 'elements': list(elements.values())[:6],
            'performanceCount': performance_count, 'monkeyCount': monkey_count}


@router.get('/projects/{project_id}/images')
def ui_project_images(project_id: str, request: Request):
    try:
        return manager(request).store.images.list_images(project_id)
    except ValueError as error:
        raise HTTPException(404, str(error)) from error


@router.post('/projects/{project_id}/images', status_code=201)
async def save_ui_project_image(project_id: str, request: Request,
                                name: str = Form(min_length=1, max_length=120),
                                source: Literal['roi', 'element'] = Form(),
                                file: UploadFile = File(...),
                                region: str | None = Form(default=None)):
    data = await file.read(MAX_PNG + 1)
    if len(data) > MAX_PNG:
        raise HTTPException(400, 'PNG 图片最大为 8 MB')
    try:
        coordinates = json.loads(region) if region else None
        if coordinates is not None and not isinstance(coordinates, dict):
            raise ValueError('图片坐标无效')
        async with manager(request).lock:
            return await asyncio.to_thread(manager(request).store.images.save, project_id, name, source, data, coordinates)
    except (ValueError, TypeError) as error:
        raise HTTPException(400, str(error)) from error


@router.get('/projects/{project_id}/images/{image_id}')
def ui_project_image(project_id: str, image_id: str, request: Request):
    library = manager(request).store.images
    try:
        library.require_project(project_id)
        path = library.path(image_id, project_id)
        if project_id == DEFAULT_PROJECT and not path.is_file():
            path = library.path(image_id)
    except ValueError as error:
        raise HTTPException(404, str(error)) from error
    if not path.is_file():
        raise HTTPException(404, '图片不存在')
    return FileResponse(path, media_type='image/png', headers={'X-Content-Type-Options': 'nosniff', 'Cache-Control': 'no-cache'})


class ImageTarget(BaseModel):
    source: Literal['library', 'legacy'] = 'library'


def image_deletion_details(store, project_id, image_id, source):
    store.images.require_project(project_id)
    store.images.path(image_id, project_id)
    if source == 'legacy':
        if project_id != DEFAULT_PROJECT or not store.images.path(image_id).is_file():
            raise ValueError('图片不存在')
        ids = {image_id}
        paths = [store.images.path(image_id)]
    else:
        with store.images.connect() as conn:
            row = conn.execute('SELECT name FROM ui_images WHERE project_id=? AND id=? AND hidden=0',
                               (project_id, image_id)).fetchone()
            if row is None:
                raise ValueError('图片不存在')
            ids = {image_id}
            ids.update(item['id'] for item in conn.execute(
                'SELECT id FROM ui_images WHERE project_id=? AND name=? AND hidden=1', (project_id, row['name'])))
        paths = [store.images.path(key, project_id) for key in ids]

    def references(case):
        for step in case.get('steps', []):
            options = (step.get('condition') or step).get('options') or {}
            if options.get('baselineId') not in ids:
                continue
            owner = options.get('baselineProjectId')
            if (source == 'legacy' and not owner) or (source == 'library' and owner == project_id):
                return True
        return False

    with store.connect() as conn:
        cases = [json.loads(row[0]) for row in conn.execute('SELECT body FROM cases')]
    affected = [{'id': case['id'], 'name': case.get('name', '')}
                for case in cases if references(case)]
    return ids, paths, affected, references


@router.post('/projects/{project_id}/images/{image_id}/references')
async def ui_image_references(project_id: str, image_id: str, value: ImageTarget, request: Request):
    async with manager(request).lock:
        try:
            _, _, affected, _ = image_deletion_details(manager(request).store, project_id, image_id, value.source)
        except ValueError as error:
            raise HTTPException(404, str(error)) from error
    return {'cases': affected}


@router.post('/projects/{project_id}/images/{image_id}/delete')
async def delete_ui_image(project_id: str, image_id: str, value: ImageTarget, request: Request):
    service = manager(request)
    store = service.store
    async with service.lock:
        try:
            ids, paths, affected, references = image_deletion_details(store, project_id, image_id, value.source)
        except ValueError as error:
            raise HTTPException(404, str(error)) from error
        for run_id in service.tasks:
            run = store.get('runs', run_id)
            if references(run.get('testCase') or {}):
                raise HTTPException(409, '图片正在被运行中的用例使用，请等待运行结束')
        moved = []
        try:
            with store.connect() as conn:
                conn.execute('BEGIN IMMEDIATE')
                for path in paths:
                    if path.is_file():
                        temp = path.with_name(f'.delete-{uuid.uuid4().hex}.tmp')
                        path.replace(temp)
                        moved.append((path, temp))
                if value.source == 'library':
                    conn.executemany('DELETE FROM ui_images WHERE project_id=? AND id=?',
                                     [(project_id, key) for key in ids])
        except Exception as error:
            for path, temp in reversed(moved):
                if temp.exists():
                    temp.replace(path)
            if isinstance(error, OSError):
                raise HTTPException(409, '删除图片失败，请检查文件权限') from error
            raise
        errors = []
        for _, temp in moved:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                errors.append(str(temp))
        return {'deleted': True, 'affectedCases': affected, 'cleanupErrors': errors}


@router.post('/baselines', status_code=201)
async def upload_baseline(request: Request, file: UploadFile = File(...)):
    data = await file.read(MAX_PNG + 1)
    if len(data) > MAX_PNG:
        raise HTTPException(400, '基准 PNG 最大为 8 MB')
    try:
        width, height = png_size(data)
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    baseline_id = hashlib.sha256(data).hexdigest()
    async with manager(request).lock:
        directory = manager(request).store.baselines
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / f'{baseline_id}.png'
        if not target.exists():
            temporary = directory / f'{uuid.uuid4().hex}.tmp'
            try:
                temporary.write_bytes(data)
                temporary.replace(target)
            finally:
                temporary.unlink(missing_ok=True)
    return {'id': baseline_id, 'width': width, 'height': height}


@router.post('/cases')
async def case_save(value: TestCase, request: Request):
    async with manager(request).lock:
        store = manager(request).store
        try:
            store.validate_baselines(value)
        except ValueError as error:
            raise HTTPException(400, str(error)) from error
        body = value.model_dump()
        try:
            previous = store.get('cases', value.id)
            if previous['version'] != value.version:
                raise HTTPException(409, '用例已被修改，请重新加载后编辑')
            body['version'] = previous['version'] + 1
        except KeyError:
            body['version'] = 1
        store.put('cases', body)
        return body


@router.post('/cases/{case_id}/delete')
async def case_delete(case_id: str, request: Request):
    with manager(request).store.connect() as conn:
        conn.execute('DELETE FROM cases WHERE id=?', (case_id,))
    return {'deleted': True}


class ExportRequest(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=100)


class ScanRequest(BaseModel):
    serial: str = Field(pattern=r'^[a-zA-Z0-9._:-]{1,128}$')
    scope: ExploreScope = Field(default_factory=lambda: ExploreScope(autoNavigation=True))
    openSettings: bool = True


@router.post('/scans', status_code=201)
async def scan_start(value: ScanRequest, request: Request):
    if value.scope.allowedControls or value.scope.visualAssertion:
        raise HTTPException(400, '扫描阶段只收集结构，不操作开关或调用模型')
    steps = []
    if value.openSettings:
        steps.append(Step(id='open-settings', type='settings', prompt='打开系统设置入口'))
    steps.append(Step(id='scan', type='scan', prompt='扫描页面结构', timeoutMs=300000, exploration=value.scope))
    try:
        return await manager(request).start(RunRequest(serial=value.serial, testCase=TestCase(name='页面结构扫描', steps=steps), timeoutSeconds=360))
    except (ValueError, OSError) as error:
        raise HTTPException(409, str(error)) from error


@router.post('/cases/export')
async def cases_export(value: ExportRequest, request: Request):
    output = io.BytesIO()
    store = manager(request).store
    included_baselines = set()
    includes_can = False
    with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as archive:
        for key in dict.fromkeys(value.ids):
            try:
                case = store.get('cases', key)
            except KeyError:
                raise HTTPException(404, '导出用例不存在')
            archive.writestr(f"cases/{case['id']}.json", json.dumps(case, ensure_ascii=False, indent=2))
            archive.writestr(f"parameters/{case['id']}.json", json.dumps({p['name']: '' if p['secret'] else p['default'] for p in case['parameters']}, ensure_ascii=False, indent=2))
            for step in case['steps']:
                includes_can = includes_can or step['type'] in CAN_STEPS
                operation = step.get('condition') or step
                options = operation.get('options') or {}
                baseline_id = options.get('baselineId')
                if not isinstance(baseline_id, str) or not re.fullmatch(IMAGE_ID, baseline_id):
                    continue
                if baseline_id not in included_baselines:
                    path = store.images.path(baseline_id, options.get('baselineProjectId'))
                    if not path.is_file():
                        raise HTTPException(409, '用例的基准图缺失，请重新上传后导出')
                    archive.write(path, f'baselines/{path.name}')
                    included_baselines.add(baseline_id)
        if included_baselines:
            archive.writestr('baselines/README.txt', '运行带图像断言的用例时，在 runner 输入中设置 baselineDir 为解压后的 baselines 绝对路径。\n元素区域断言需要 Python 环境安装 uiautomator2。可通过 pythonExecutable 指定该 Python 的路径。\n')
        readme = ('格式版本 1。需要本项目 tools/ui-test 执行器及 npm ci 安装依赖。\n'
                  '用例 JSON 作为 runner 输入的 testCase，参数 JSON 作为 parameters；另需指定 serial。\n'
                  '密钥通过本机 .env 或环境变量配置。敏感参数默认留空。\n')
        if includes_can:
            readme += '包含 CAN 步骤的用例请导入工作台运行，并先在总线页面打开对应 DBC、设备和通道。\n'
        archive.writestr('README.txt', readme)
    return Response(output.getvalue(), media_type='application/zip', headers={'Content-Disposition': 'attachment; filename="ui-cases.zip"'})


@router.get('/runs')
async def runs_list(request: Request):
    runs = manager(request).store.all('runs')
    return [{**run, 'testCase': {**{k: run['testCase'][k] for k in ('id', 'name', 'version')},
                                'projectId': run['testCase'].get('projectId') or DEFAULT_PROJECT}} for run in runs]


@router.post('/runs/{run_id}/delete')
async def delete_ui_run(run_id: str, request: Request):
    service = manager(request)
    async with service.lock:
        try:
            run = service.store.get('runs', run_id)
        except KeyError as error:
            raise HTTPException(404, '运行记录不存在') from error
        if run_id in service.tasks or run.get('state') not in TERMINAL:
            raise HTTPException(409, '运行中的记录不能删除')
        path = Path(run.get('outputDir') or '')
        if not re.fullmatch(r'[a-f0-9]{32}', run_id) or path.name != run_id:
            raise HTTPException(409, '记录目录无效，无法删除')
        staged = None
        try:
            staged = stage_directory(path)
            with service.store.connect() as conn:
                conn.execute('DELETE FROM events WHERE run_id=?', (run_id,))
                conn.execute('DELETE FROM runs WHERE id=?', (run_id,))
        except (OSError, ValueError, sqlite3.Error) as error:
            restore_directory(staged)
            raise HTTPException(409, f'删除运行记录失败：{error}') from error
        return {'deleted': True, 'cleanupErrors': finish_directory(staged)}


@router.post('/runs', status_code=201)
async def run_start(value: RunRequest, request: Request):
    try:
        return await manager(request).start(value)
    except (ValueError, OSError) as error:
        raise HTTPException(409, str(error)) from error


def get_stress(service, batch_id):
    try:
        return service.store.get('stress_batches', batch_id)
    except KeyError:
        raise HTTPException(404, '未找到压测任务') from None


@router.post('/stress', status_code=201)
async def stress_start(value: StressRequest, request: Request):
    service = manager(request)
    try:
        case = service.store.get('cases', value.caseId)
    except KeyError:
        raise HTTPException(404, '未找到用例，请先保存到用例库') from None
    try:
        run = RunRequest(serial=value.serial, testCase=case, parameters=value.parameters,
                         timeoutSeconds=value.timeoutSeconds)
        return await service.stress.start(run, value.repetitions, value.stopOnFailure)
    except (ValueError, OSError) as error:
        raise HTTPException(409, str(error)) from error


@router.get('/stress')
def stress_list(request: Request, projectId: str = DEFAULT_PROJECT):
    return manager(request).store.stress_batches(projectId)


@router.get('/stress/{batch_id}')
def stress_detail(batch_id: str, request: Request, offset: int = Query(0, ge=0),
                  limit: int = Query(50, ge=1, le=100), failures: bool = False):
    service = manager(request)
    batch = get_stress(service, batch_id)
    return {'batch': batch, **service.store.stress_rounds(batch_id, offset, limit, failures)}


@router.get('/stress/{batch_id}/report')
def stress_report(batch_id: str, request: Request):
    service = manager(request)
    batch = get_stress(service, batch_id)
    body = {'batch': batch, 'rounds': service.store.stress_rounds(batch_id, limit=2000)['items']}
    return Response(json.dumps(body, ensure_ascii=False), media_type='application/json',
                    headers={'Content-Disposition': f'attachment; filename="ui-stress-{batch_id}.json"'})


@router.get('/stress/{batch_id}/rounds/{number}/screenshot')
def stress_screenshot(batch_id: str, number: int, request: Request, step: int | None = None):
    service = manager(request)
    batch = get_stress(service, batch_id)
    if (not 1 <= number <= batch['completed'] or not re.fullmatch(r'[a-f0-9]{32}', batch_id)
            or step is not None and not 1 <= step <= MAX_FAILURE_STEPS):
        raise HTTPException(404, '未找到此轮故障截图')
    filename = f'{number}.jpg' if step is None else f'{number}-{step}.jpg'
    path = service.stress.evidence_dir(batch_id) / filename
    if not path.is_file():
        raise HTTPException(404, '未找到此轮故障截图')
    return FileResponse(path, media_type='image/jpeg', headers={'X-Content-Type-Options': 'nosniff'})


@router.post('/stress/{batch_id}/stop')
async def stress_stop(batch_id: str, request: Request):
    service = manager(request)
    get_stress(service, batch_id)
    return await service.stress.stop(batch_id)


@router.post('/stress/{batch_id}/delete')
async def stress_delete(batch_id: str, request: Request):
    service = manager(request)
    async with service.lock:
        get_stress(service, batch_id)
        if batch_id in service.stress.tasks:
            raise HTTPException(409, '压测仍在运行，请先停止')
        staged = None
        try:
            staged = stage_directory(service.stress.evidence_dir(batch_id))
            with service.store.connect() as conn:
                conn.execute('DELETE FROM stress_rounds WHERE batch_id=?', (batch_id,))
                conn.execute('DELETE FROM stress_batches WHERE id=?', (batch_id,))
        except (OSError, ValueError, sqlite3.Error) as error:
            restore_directory(staged)
            raise HTTPException(409, f'删除压测记录失败：{error}') from error
        return {'deleted': True, 'cleanupErrors': finish_directory(staged)}


@router.get('/runs/{run_id}')
async def run_get(run_id: str, request: Request):
    return get_run(request, run_id)


@router.get('/runs/{run_id}/events')
async def run_events(run_id: str, request: Request, after: int = 0):
    get_run(request, run_id)
    return manager(request).store.events(run_id, after, limit=10000)


@router.get('/runs/{run_id}/report')
async def structured_report(run_id: str, request: Request):
    run = get_run(request, run_id)
    # Parameters are never stored in a run; the snapshot contains references only.
    body = {'run': run, 'events': manager(request).store.events(run_id)}
    return Response(json.dumps(body, ensure_ascii=False, indent=2), media_type='application/json', headers={'Content-Disposition': f'attachment; filename="ui-report-{run_id}.json"'})


@router.get('/runs/{run_id}/draft')
async def execution_draft(run_id: str, request: Request):
    run = get_run(request, run_id)
    if run['state'] not in TERMINAL:
        raise HTTPException(409, '执行结束后才能生成草稿')
    return draft_from_run(run, manager(request).store.events(run_id))


@router.get('/runs/{run_id}/metrics')
async def run_metrics(run_id: str, request: Request):
    run = get_run(request, run_id)
    return step_metrics(run, manager(request).store.events(run_id), request.app.state.manager.store)


@router.post('/runs/{run_id}/cancel')
async def run_cancel(run_id: str, request: Request):
    get_run(request, run_id)
    return await manager(request).cancel(run_id)


@router.get('/runs/{run_id}/artifacts/{filename}')
async def artifact(run_id: str, filename: str, request: Request):
    run = get_run(request, run_id)
    root = Path(run['outputDir']).resolve()
    path = Path(run['report']) if filename == 'report.html' and run.get('report') else root / filename
    path = path.resolve()
    if root not in path.parents or not path.is_file() or path.suffix not in {'.png', '.html', '.json'} or run['sensitive']:
        raise HTTPException(404, '证据不存在')
    headers = {'Content-Security-Policy': "sandbox allow-scripts", 'X-Content-Type-Options': 'nosniff'} if path.suffix == '.html' else {}
    return FileResponse(path, headers=headers)
