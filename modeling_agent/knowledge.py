"""Original method cards and inspectable local passage retrieval; no hidden web fetches."""
import re

# Decision aids, never numerical findings or claims of a guaranteed best model.
METHODS = [
 ('prediction','预测与解释','回归 分类 感官 预测 特征', '均值/多数类 → 线性或广义线性模型 → 树模型；小样本优先正则化，只有验证支持时再融合。', '分组或时间外推验证；预处理只拟合训练折；调参使用内层验证。', '折外预测散点、残差分层、校准曲线、误差置信区间。', '改进来自哪类样本？移除新增特征或融合环节后收益是否保留？'),
 ('optimization','优化与调度','优化 调度 路径 储能 资源 分配', '先定义目标、可行域和约束；小规模精确法作基线，大规模才考虑分解或启发式。', '可行性、约束残差、最优界或小规模对照、时间预算与多种子稳定性。', '甘特图、资源轨迹、Pareto 前沿、成本分解与约束裕度图。', '比较在相同算时下的解质量；别把改算法名字当创新。'),
 ('mechanism','机理与动力学','微分 物理 动力学 传染 热 力', '守恒关系 → 状态方程 → 参数辨识；先做量纲核验再增加复杂机制。', '平衡点、极限情形、参数可辨识性、步长收敛与观测误差传播。', '状态轨迹、相图、参数敏感性与观测拟合区间。', '新增机制能否解释原模型解释不了的现象？'),
 ('timeseries','时间序列','时间 序列 趋势 季节 负荷', '季节朴素基线 → 统计模型或滞后特征模型；区分预测期和可获得的外生变量。', '滚动回测、有间隔的时间切分；禁止未来信息和跨界插值。', '滚动误差、预测带、季节分解与多步误差热力图。', '检验结构变化或时变机制带来的样本外收益。'),
 ('causal','关联与因果','因果 干预 政策 处理 混杂', '先区分预测与干预问题；画因果关系并说明识别假设，再讨论匹配、双重差分或工具变量是否适用。', '重叠性、平行趋势或工具有效性；安慰剂与未观测混杂敏感性。', '效应区间、事件研究图、处理前平衡性。', '没有识别条件时只陈述关联，不能由重要性推导原因。'),
 ('generation','生成与迁移','生成 迁移 分布 最优传输 风格', '经验重采样作基线；约束重心、概率模型或最优传输须保持联合关系与物理边界。', '留出分布距离、覆盖/方差/复制率、约束满足率；生成样本不算真实观测。', '分布对照、运输图、预算—可行率曲线与联合分布图。', '比较加入约束前后的质量与覆盖损失，验证机制价值。'),
 ('network','网络与空间','网络 图 空间 地理 流量', '先定义节点、边和距离的实际含义；最短路、流模型或空间统计取决于题目目标。', '连通性、空间留出、边阈值敏感性；相关网络不表示因果网络。', '地图流向、社区结构、路径覆盖与边权敏感性。', '对照空间/网络结构被移除后的模型表现。'),
 ('evaluation','评价与决策','评价 排序 权重 指标', '先确定决策目标与可比较尺度；可解释基线、Pareto 分析、权重情景比机械套用综合评分更有用。', '权重敏感性、排序翻转、冗余指标与单位处理；说明主观偏好。', 'Pareto 图、排名区间、权重敏感性和指标剖面。', '证明评价与题目目标一致；不能只靠新权重公式声称创新。'),
 ('uncertainty','不确定性与稳健性','误差 稳健 鲁棒 灵敏 不确定', '识别测量、参数、结构与随机波动来源；选择匹配来源的重采样、情景或鲁棒方法。', '按独立观测单元重采样；报告区间覆盖与极端情景代价。', '误差传播带、龙卷风图、情景矩阵与稳定性分布。', '收益和稳健性的权衡需用相同约束和预算比较。'),
 ('writing','论文表达与证据','论文 摘要 图表 创新 写作', '每小节围绕题目难点→选择依据→模型→结果→检验→边界；摘要只写已验证结果。', '每个数字可追溯到结果文件；符号、单位、训练划分前后一致；不编造引用。', '先写要证明的判断，再选择能证明判断的图；避免装饰性三维图。', '创新写清原问题、机制变化、对照收益、失效条件四项。')
]


def cards():
    return [dict(zip(('id','title','tags','approach','validation','figures','innovation'),row)) for row in METHODS]


def tokens(text):
    text=str(text).lower()
    words=set(re.findall(r'[a-z0-9_]{2,}',text))
    for chunk in re.findall(r'[\u4e00-\u9fff]+',text):
        words.update(chunk[i:i+2] for i in range(max(0,len(chunk)-1)))
    return words


def search(p,query,limit=12):
    query=str(query).strip()[:1000]
    if not query: return []
    target=tokens(query);hits=[]
    for s in p['sources']:
        for page in s['pages']:
            text=page.get('text','')
            for start in range(0,len(text),650):
                chunk=text[start:start+900]
                score=len(target & tokens(chunk))
                if score:
                    hits.append({'ref':f"{s['id']}#p{page['page']}",'title':s['name'],'text':chunk,'score':score,'offset':start})
    for card in cards():
        score=len(target & tokens(' '.join(card.values())))
        if score: hits.append({'ref':'METHOD:'+card['id'],'title':card['title'],'text':card['approach']+' '+card['validation']+' '+card['innovation'],'score':score})
    return sorted(hits,key=lambda h:h['score'],reverse=True)[:limit]


def context(p):
    import json
    return json.dumps({'字段约定':p.get('contracts',[]),'资料登记':p.get('references',[]),
                       '知识提示':search(p,(p['notes']+' '+ ' '.join(pg.get('text','')[:1200] for s in p['sources'] if s.get('kind')=='problem' for pg in s['pages']))[:3000],5)},ensure_ascii=False)[:9000]
