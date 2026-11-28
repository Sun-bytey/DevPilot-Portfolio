import { describe, expect, it } from 'vitest';
import { formInput } from '../src/api/issues';
describe('工单表单', () => {
  it('保留步骤顺序并去除空行，未分配负责人使用 null', () => {
    const body = formInput(
      ' 工单测试标题 ',
      ' 描述 ',
      ' 步骤一\r\n\n 步骤二 ',
      '验收通过',
      'high',
      '',
    );
    expect(body.reproduction_steps).toEqual(['步骤一', '步骤二']);
    expect(body.assignee_id).toBeNull();
    expect(body.title).toBe('工单测试标题');
  });
  it('拒绝不完整工单和超长步骤', () => {
    expect(() => formInput('短', '描述', '步骤', '条件', 'medium', '')).toThrow('标题');
    expect(() => formInput('工单测试标题', '', '步骤', '条件', 'medium', '')).toThrow('描述');
    expect(() => formInput('工单测试标题', '描述', ' ', '条件', 'medium', '')).toThrow('复现步骤');
    expect(() => formInput('工单测试标题', '描述', '步骤', 'x'.repeat(501), 'medium', '')).toThrow(
      '验收条件',
    );
  });
});
