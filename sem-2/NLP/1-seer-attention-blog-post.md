# Seer Attention: Trainable Sparse Attention

**Keywords**: _Long cotext, LLM inference, Decoding, Masked Self-Attention, KV Cache, QGA, PagedAttention, FlashAttention, RoPE, Sparse Attention, Quest, SeerAttention-R._


# Introduction - Exact Attention

This section introduces modern approaches to **Exact Attention** used in LLMs from very basics. A prepared reader is may freely skip this section, however it can be useful to consult as the introduced notations will be used across the whole post.
## Attention

Given an input prompt sequence of length $t_0$, **LLM inference** in decoders tracks two phases:

0. **Prefilling** - the phase right before generating the first output token, which constructs KV cache out of prompt tokens, employing casual **masked self-attention**. Prompt tokens are mapped to the key, query and value projections (stacked into matrices $\mathbf{Q}_0, \mathbf{K}_0, \mathbf{V}_0 \in \mathbb{R}^{t_0 \times d}$). Since the whole sequence is already known, attention is calculated **in parallel** as the whole bulk. $K_0$ and $V_0$ are then kept in GPU memory (HBM) so that they don't have to be recomputed again, while query matrix $\mathbf{Q}_0$ is discarded. _In encoder-decoder architectures this step also includes *cross-attention*_. Finally, the last token is fed to the model's head to sample the first token. The next tokens's key and value representations are appended to $\mathbf{K}_0, \mathbf{V}`_0$.

1. **Decoding**: a newly output token $\tau_t$ attends to keys and values $\mathbf{K}_t, \mathbf{V}_t$ of the processed sequence so far (**_prefix_**), indexed from $-t_0$ to $t$, and the next token $\tau_{t+1}$ is sampled. The autoregressive nature of this phase is exactly what makes it difficult to parallelize, in contrast to other attention layers, and one cannot simply calculate attention for the whole sequence. 

For the given sequence, composed of prompt tokens (whose $K,V$ projections are cached) and appended newly generated output tokens, attention is calculated as follows:

$$\displaystyle Attn(t) = \text{softmax}\left(\mathbf{Q K^T}{\sqrt{d^{-1}}}\right)\mathbf{V} \in \mathbb{R}^{t \times d}\tag{0}$$

In decoding phase these autoregressively filled matrices $\mathbf{Q}\equiv\mathbf{Q}_{t}\in \mathbb{R}^{t \times d};\ \mathbf{K}\equiv\mathbf{K}_{t},\ \mathbf{V}\equiv\mathbf{V}_{t}\in \mathbb{R}^{(t+t_0) \times d}$ are query-, key- and value-projection vectors (packed into matrices rowwise) respectively assembled at timestep $t$ of the decoding process, and $t_0$ is the length of the prompt sequence, $d$ - dimension of projections.

In modern _long reasoning_, LLMs predominantly drop explicit cross-attention layers in favour of concatenating everything into one long prompt, which cached attention keys and values' vectors are kept in HBM and read with a significant latency as opposed to on-chip memory (SRM). That's why accelerating GPU's access to self-attention values is crucial.

## Autoregressive KV Cache

Natural fix to this problem is to cache intermediate results, reused at every step when a newly generated token queries cached values, during decoding phase.

Let $\mathbf{a}_t=\text{softmax}\left(\mathbf{q}_t \mathbf{K}_{t}^\mathbf{T} {\sqrt{d^{-1}}}\right)\mathbf{V}_{t} \in \mathbb{R}^{1\times d}$ - attention computed for the newly generated token $\tau_t$ at timestep $t$, and $\mathbf{q}_t,\ \mathbf{k}_t,\ \mathbf{v}_t$ - its query, key and value projections of $\tau_t$. One can clearly decompose masked self-attention as follows:

$$Attn(t) = \text{softmax}\left(\mathbf{Q}_{t} \mathbf{K^T}_{t} {\sqrt{d^{-1}}}\right)\mathbf{V}_{t} = \begin{bmatrix}
    Attn(t-1)\\
    \mathbf{a}_t
\end{bmatrix} 
\tag{1}$$


<a id="last-row-attention"></a>

In its turn, the last row is decomposed as

$$\mathbf{a}_t \equiv
    \text{softmax}\left(\mathbf{q}_t  \begin{bmatrix} \mathbf{K}_{t-1}^\mathbf{T},\ \mathbf{k}_t^\mathbf{T} \end{bmatrix} {\sqrt{d^{-1}}}\right)
    \begin{bmatrix}
    \mathbf{V}_{t-1} \\
    \mathbf{v}_t
\end{bmatrix}
\tag{2}
$$

_For simplification, $\sqrt{d^{-1}}$ is dropped in exponents in all the derivations below._

Since attention of the previous $i<t$ tokens does not change, it suffices to calculate only this attention vector at each step, while appending key- and value-projections of the last token to KV cache $(K_t, V_t)$. This fact will be widely used in the further derivations. As the result, the whole computation complexity decreases from $\mathcal{O}(N^2)$ to $\mathcal{O}(N)$, where $N$ is final sequence length - however, at the cost of keeping accumulated cache in HBM. As soon as the prefix value is small this is not a problem, but for large token contexts it becomes a dominant constraint both in terms of size and access speed to the memory.



## Arithmetic intensity & Memory Cost of Keeping KV Cache
<!-- or Arithmetic Intensity of Loading GPU and HBM -->

$$\alpha=\frac{\text{FLOPS}}{\text{bytes}} \tag{3}$$
## Optimization of KV Cache Structure
### GQA

**Grouped query attention** ([Ainslie et al., 2023](https://arxiv.org/abs/2305.13245)) divides query heads into $G$ groups, each of which shares a single key head and value head, thus substantially decreasing memory requirements associated with KV cache during decoding while preserving near-optimal quality.

Given $H$ query heads, the number of key-value heads is defined as $G=H/g$, where $g$ - number of query heads in each group corresponding to one key-value pair. If $g=1$, GQA turns into MHA. The larger the group size, the less memory it's necessary to allocate for KV cache - however, at the cost of decreased quality of attention approximation. Since larger models relatively less suffer from memory bandwidth overhead while scaling $H$ as model size increases, GQA scales arithmetic intensity of attention as 

<!-- check this expression and elaborate derivation & importance for scaling models -->
$$\alpha = \frac{d^2H+Hd}{H/g} \approx g$$

<!-- center caption + mb elaborate a bit -->
<img src="https://arxiv.org/html/2305.13245v3/images/gmq_architecture.png">
<p align="center">Grouped query attention scheme illustrated for $g=2$ and $H=8$. Illustration from the original paper.</p>



### PagedAttention

The default way of allocating KV Cache is using a contiguous bulk of HBM memory. However, there are two problems that arise:
1) Multiple sequences generated at once (in **parallel decoding** or **beam search**) usually have different length in the same batch, that can share some of the KV cache (e.g. context). In such the case sharing memory is at least inpractical, if not infeasible, if it's stored in separate contiguous spaces.
2) KV cache grows and shrinks dynamically as a model generates new tokens, the sequence length $t$ is not known apriory, which becomes a problem on large scale (e.g. 1M tokens).

**PagedAttention**, introduced in [Kwon et al., 2023](https://arxiv.org/abs/2309.06180) along with the implementing engine _vLLM_, translates the idea of paging virtual memory in operating systems onto KV cache by splitting it into _logical blocks_ ("pages"), each of which can contain the attention keys and values of a fixed number of tokens. These blocks are stored in a small page table which maps to the _physical blocks_ ("frames") onto which HBM is split into (e.g. 16 tokens each). The allocation is performed by a _block engine_ in non-contiguous manner.

New tokens grow the page table by appending another block. A finished sequence returns all of its blocks to a free list. The attention kernel takes the page as an extra niput and gathers corresponding K/V blocks.

> "KV cache is managed as in OS’s virtual memory: one can think of blocks as pages, tokens as bytes, and requests as processes. This design alleviates internal fragmentation by using relatively small blocks and allocating them on demand. Moreover, it eliminates external fragmentation as all blocks have the same size. Finally, it enables memory sharing at the granularity of a block, across the different sequences associated with the same request or even across the different requests."
> _Kwon et al., 2023_

A great interactive visualisation and code of paged KV cache is available [here](https://kvcache.cobanov.dev/#paged).

## FlashAttention
**FlashAttention (FA)** is an attention implementation kernel, introduced in [Dao et al. (2022)](https://arxiv.org/abs/2205.14135), provides further optimization by making attention algorithm IO-aware by accounting read-write overhead between different GPU memory layers (SRAM, HBM).

The core idea - to [**tile the matrices**](#blocked-computation), keep intermediate values in fast on-chip memory (SRAM, registers) and compute attention block by block, while [**accumulating softmax**](#online-softmax) statistics gradually. This moves overhead from attention computations to KV cache access. 

The algorithm is based on three optimization techniques build upon each other. 

<a id="online-softmax"></a>

### 1. Online SoftMax
For masked self-attention, given timestep $t$, the last $t$-token queries keys and aggregates values as follows:
$$\displaystyle\text{softmax}\left(\mathbf{q}_t  \mathbf{K}_{t}^{\mathbf T}\right) 
= \frac{\operatorname{\mathbf{exp}}(\mathbf{q}_t  \mathbf{K}_t^\mathbf{T})}{\displaystyle\sum_{j=-t_0}^t \exp(\mathbf{q}_t  \mathbf{k}_{j}^\mathbf{T})} 
\equiv \frac{\operatorname{\mathbf{exp}}(\mathbf{q}_t \mathbf{K}_t^\mathbf{T} - m_t \ \mathbf{1}_{1\times t})}{\underbrace{\sum_{j=-t_0}^t \exp(\mathbf{q}_t  \mathbf{k}_j^\mathbf{T} - m_t)}_{l_t}} \equiv $$
$$
\equiv \frac{\operatorname{\mathbf{exp}}(\mathbf{q}_t  \mathbf{K}_t^\mathbf{T} - m_t \ \mathbf{1}_{1\times t})}{l_{t-1} \underbrace{\exp(m_{t-1}-m_t)}_{\text{rescaling the sum}} + \exp(\mathbf{q}_t \mathbf{k}_t^\mathbf{T} - m_t)} \in \mathbb{R}^{1\times t} \tag{4}
$$

where here and below bold $\operatorname{\mathbf{exp}}: \mathbb{R}^{1\times t} \rarr \mathbb{R}^{1\times t}$ exponentiates each input row-vector's entry independently; $\mathbf{1}_{1\times t}$ is a row-vector of ones; $m_t$ is a recursively updated maximum attention score, introduced for numerical stability (to prevent overflow):
$$m_t := \max(m_{t-1}, \mathbf{q}_t  \mathbf{k}_t^\mathbf{T}),\ m_0:=-\infty$$ 

and $l_t$ is a recursively updated sum of exponents, $l_0:=0$. Both statistics are scalar numbers, which can be updated in parallel. This algorithm does not change calculation complexity, but decreases number of accesses to HBM from $\mathcal{O}(N^2)$ to $\mathcal{O}(N)$ _wrt. sequence length_ while leaving space complexity unchanged.

Hence the idea behind the algorithm, presented in [Milakow and Gimelshein (2018)](https://arxiv.org/abs/1805.02867), is to store running maximum score and sum of exponents, while updating when necessary.

<a id="lazy-attention"></a>

### 2. Lazy Attention
Introduced in [Rabe and Staats (2022)](https://arxiv.org/abs/2112.05682), this implementation modifies attention calculation by recursively updating the attention sum, while delaying division inside the softmax operation until the end of the attention operation.

Applying this idea to the online softmax formula [above](#online-softmax), one obtains an expression for _lazy_ self-attention for the last token:

$$\displaystyle \mathbf{a}_t = \frac{\overbrace{\displaystyle\sum_{j=-t_0}^{t} \exp(\mathbf{q}_t \mathbf{k}_{j}^\mathbf{T}) \mathbf{v}_j}^{\text{running sum } \mathbf s_t}}{\underbrace{\displaystyle\sum_{j''=-t_0}^t \exp(\mathbf{q}_t \mathbf{k}_{j''}^\mathbf{T})}_{l'_t \text{ (not normalized } l_t\text{)}}} \equiv \frac{\mathbf{s}_{t-1}\overbrace{\exp(m_{t-1}-m_t)}^{\text{rescaling old } \mathbf{s}} +\exp(\mathbf{q}_t\mathbf{k}_t^\mathbf{T} - m_t)  \mathbf{v}_t }
{l'_{t-1} \underbrace{\exp(m_{t-1}-m_t)}_{\text{rescaling old } l_t'}+ \exp(\mathbf{q}_t \mathbf{k}_t^\mathbf{T} - m_t)} = \frac{\text{updatable } \mathbf{s}_t}{\text{updatable } l_t}\ \ \tag{5}$$

<!-- overbrace exp qk-m_t as p - will be used later -->

Where the sum in the numerator $\mathbf{s}_t \in \mathbb{R}^d,\ \mathbf{s}_0:=\mathbf{0}$ is calculated recursively, and $l'_t,\ m_t$ are calculated in the similar manner as above.

By storing attention sum $\mathbf{s}_t$ in on-chip memory, this attention algorithm never fully materialises the matrices, requiring only $\mathcal{O}(\log N)$ memory _wrt. sequence length_ to store an additional index into the list of queries, as opposed to $\mathcal{O}(N^2)$ of standard calculation. Since all the intermediate attention matrix $\mathbf{s}_{(\cdot)}$ parts are forgotten at the course of summation, authors apply checkpointing of the gradients to the summing function to furher reuse them in the backpropagation pass.

In modern **attention kernels**, e.g. in **Flash attention** family, the operations of updating $l_t$, $m_t$ and $\mathbf{s}_t$ are fused with matrix multiplications inside kernels to fully utilize GPU gates.

<a id="blocked-computation"></a>

### 3. Blocked Computation
Each output row of attention only needs a corresponding row of $Q$ matrix and all $K, V$  (see [**Eq. (2)**](#last-row-attention)), thus one could split these matrices into blocks and iterate over blocks: load one $Q$ block and one $K/V$ block into SRAM, compute intermediate scores, accumulate the output partially and repeat.

The algorithm is precisely described and illustrated [in this blog](https://astralord.github.io/posts/transformer-inference-optimization-toolset/#flashattention). The purpose of this section is to make described relationships more explicit by building parallels with the much simpler algorithm for lazy attention [above](#lazy-attention). The algorithm presented below represents the second version of Flash Attention.

Firstly, matrices are blocked as follows:

0) During **prefilling** phase, $\mathbf{Q}$ is split into $\lceil t_0/B\rceil$ blocks and $\mathbf{K}, \mathbf{V}$ are split into $\lceil t_0/B_{KV}\rceil$ along sequence dimension (rowwise) to fit to SRAM. 
1) In **decoding** phase $Q$ may be split into blocks of size $1$, of size equal to the number of generated tokens (**chunked decoding** or **speculative decoding**) or number of stacked tokens $g$ of Q-group in case of [**GQA**](#gqa). 
    > To follow the tradition of the previous denotations, in such cases index variable $i$ can be substituted with the "last" index $t$. However, for the sake of generality, $i$ is used here.

Then inside two nested loops - over blocks of $Q$ and $K,V$, the attention, calculated for the blocks $\mathbf{Q}_{\# i}:=[\mathbf{q}^T_{iB},\dots,\mathbf{q}^T_{(i+1)B-1}]^T$ and $\mathbf{K}_{\#j},\mathbf{V}_{\#j}$ (defined analagously) at each step $i,j$ with indexing over blocks (indicated using hash) and dropped normalisation term, looks like this:

$$\mathbf{O}_{ij}= \overbrace{\operatorname{diag}^{-1}}^{\text{rowwise div.}}(\underbrace{\sum_{j''=1}^{j} \operatorname{rowsum}\operatorname{\mathbf{exp}}(\mathbf{Q}_{\#i} \mathbf{K}_{\#j''}^\mathbf{T} - \mathbf{m}_{ij})}_{\mathbf{l}_{ij}})\displaystyle\sum_{j'=1}^j \left[\overbrace{\operatorname{\mathbf{exp}}(\mathbf{Q}_{\#i} \mathbf{K}_{\#j'}^\mathbf{T} - \mathbf{m}_{ij})}^{\mathbf{P}_{ij'}} \  \mathbf{V}_{\#j'}\right] \in \mathbb{R}^{B\times d} \tag{6}$$ 

where $\operatorname{\mathbf{exp}}: \mathbb{R}^{B\times B_{KV}} \rarr  \mathbb{R}^{B\times B_{KV}}$ exponentiates its input matrix's entries independently; $\mathbf{l}_{ij}\in \mathbb{R}^{1 \times B}$ is accumulated sum of block's sums of exponents; $\mathbf{m}_{ij}=\displaystyle\max_{j^*\le j}\operatorname{rowmax}(\mathbf{Q}_{\#i}\mathbf{K}_{\#j^*}^\mathbf{T})\in \mathbb{R}^{1\times B}$ is running rowmax up to block $\#j$. 

> The intuition behind this formula can be built upon parallels made with [**Eq. (5)**](#lazy-attention): the left term in the formula represents denominator (in vector form), while the sum on the right represents updatable attention sum in the matrix form.

These two sums over $j', j''=1...j$ are **computed recursively** by rescaling old computations and summing up each new contribution as follows, in the exat same manner as in the formula for lazy attention [above](#lazy-attention). If we denote the following blocked variables as follows:

updatable rowmaximum:

$$\mathbf{m}_i^{\text{upd}}=\operatorname{\mathbf{max}}(\mathbf{m}_i, \mathbf{m}_{ij})\in \mathbb{R}^B$$

rescaling and scaling factors:

$$\mathbf{r}_i= \operatorname{\mathbf{exp}}(\mathbf{m}_i-\mathbf{m}_i^{\text{upd}});\ \mathbf{r}_{ij}= \operatorname{\mathbf{exp}}(\mathbf{m}_{ij}-\mathbf{m}_i^{\text{upd}})$$

running sum of exponents:
$$ \mathbf{l}_{ij} =\mathbf{r}_i\ \mathbf{l}_{i, j-1} +  \mathbf{r}_{ij}\operatorname{rowsum}\operatorname{\mathbf{exp}}(\mathbf{Q}_{\#i} \mathbf{K}_{\#j}^\mathbf{T} - \mathbf{m}_{ij})\in \mathbb{R}^B$$

Then the recurrent formula for updating $\mathbf{O}_{ij} \larr \mathbf{O}_{i,j-1}$ looks as 

$$\mathbf{O}_{ij} = \underbrace{\underbrace{\operatorname{diag}^{-1}(\mathbf{l}_{ij}) }_{\text{division by sum of exps}} [\overbrace{\operatorname{diag}(\mathbf{l}_{i,j-1})}^{\text{cancel prev. div.}}\mathbf{r}_{i} \mathbf{O}_{i,j-1} + \underbrace{\mathbf{r}_{ij} \mathbf{P}_{ij} \mathbf{V}_{\#j}}_{\text{new contribution}} ]}_{\text{on-chip calculations with only SRAM used}} \tag{7}$$

Finally, tracked statistics $\mathbf{l}_i$ and $\mathbf{m}_i$ are written to HBM, along with the output block $\mathbf{O}_{i, \text{ last }j}$.

The described steps are performed for the next (i+1)-th block of $Q$ matrix.

At the end of this algorithm, i.e. once all the Q- and KV-blocks were traversed, the output is exact attention $Attn(t)\equiv [\mathbf{O}^T_1,...]^T \equiv [\mathbf{a}^T_1,...,\mathbf{a}^T_t ]^T$ as in the formula given by [**Eq. (0)**](#attention).

#### Complexity and Speedups

While the algorithm still keeps quadratic computation complexity wrt. length of a sequence, or, in the decoding context, $\mathcal{O}((t\cdot t_0+t^2)d)$, Flash Attention significantly speeds up computations and reduces HBM access.


### Different Flash Attention Kernel Versions
All the following versions of Flash Attention kernel (2,3,4) adopt the kernel for different generations of GPU by exploiting new arithmetic and parallelism capabilities of each generation. More details on it can be found [here](https://astralord.github.io/posts/transformer-inference-optimization-toolset/#flashattention--parallelism). 

#### Tile traversal
Most important from the algorithmic point of view was the second version - it swapped the outer and internal loops in the forward pass (and backward pass as well), so that the query blocks are traversed outside, and K/V blocks are traversed inside, as described in the algorithm above. Doing so allowed these optimisations:
- **Independence across query blocks** which allows to parallelize across **batch**, **heads**, and **decoded chunks** (in _speculative decoding_) or, _out of the scope of decoding context, sequence lenght_. This is especially important in the context of the two [structural optimisations](#optimization-of-kv-cache-structure) described above:
  - [**GQA**](#gqa): multiple <u>query blocks</u> (e.g. of size 1 in ordinary decoding) belongig to the query-heads within one GQA-group can be stacked together to reuse the same K/V tile loaded into SRAM/registers.
  - [**PagedAttention**](#pagedattention): <u>KV cache blocks</u>' size can be set to be equal to the PagedAttention's physical page size or its multiple (e.g. 16 or 16 tokens), alowing internal loop to load physical HBM page's content (these blocks) directly into on-chip SRAM by simply looking up from a page table.
- **Fewer intermediate HBM rewrites/delayed rescaling** by keeping Q's block statistics local, i.e. avoiding repeated writing to HBM and reducing non-matmul operations.

### Long Context 
Problems once context >128k...

## Long Context and Positional Embeddings

Problem with the standard PE...

Traditional **positional encoddings (PE)**, firstly introduced in ["Attention is All You Need" (Vaswani et al., 2018)](...), **add** positional information directly to the tokens' embeddings right before $\mathbf{W}_Q, \mathbf{W}_K, \mathbf{W}_V$ projection matrices map the embeddings $\{\mathbf{e}_t\}$ into query, key and value representations:

$$\mathbf{e}_t \rarr \mathbf{e}_t + \mathbf{p}_t \in \mathbb{R}^{1\times d}$$

where row-vector of positional embeddings is
$$\mathbf{p}_t=\begin{bmatrix}\sin \omega_1 t,\ \cos \omega_1t,\ \dots,\ \sin \omega_{d/2}t,\ \cos w_{d/2}t\end{bmatrix} \in \mathbb{R}^{1 \times d}$$

and $\omega_k=\frac{1}{10000^{2k/d}}$ - positional frequency. $\ \omega_0$ is called _base frequency_.

Even though this formulation allows for incorporating the information about <u>relative distances between tokens in the sequence</u>:


<head>
  <meta charset="UTF-8">
  <title>KaTeX Example</title>

  <!-- 1. KaTeX CSS -->
  <link rel="stylesheet" href="https://jsdelivr.net" crossorigin="anonymous">

  <!-- 2. KaTeX JS -->
  <script defer src="https://jsdelivr.net" crossorigin="anonymous"></script>

  <!-- 3. Auto-render extension -->
  <script defer src="https://jsdelivr.net" crossorigin="anonymous"
    onload="renderMathInElement(document.body, {
      delimiters: [
        {left: '$$', right: '$$', display: true},
        {left: '$', right: '$', display: false},
        {left: '\\(', right: '\\)', display: false},
        {left: '\\[', right: '\\]', display: true}
      ]
    });">
  </script>
</head>
<details>
  <summary>
    Proof
    <span class="icon"></span>
  </summary>
<body>


> The definition of PE has two nice **invariance** properties we are interested into:
> 1) The relative distance between tokens $\tau_t$ and $\tau_{t-s}$ is the same as between $\tau_{t-h}$ and $\tau_{t-q-h}$: $$\lVert \mathbf{p}_t - \mathbf{p}_{t+q}\rVert \equiv \lVert \mathbf{p}_{t-h} - \mathbf{p}_{t-s-h}\rVert$$
> 2) Their dot product is invariant: $$\langle \mathbf{p}_t, \mathbf{p}_{t-s}\rangle \equiv \langle \mathbf{p}_{t-h},\mathbf{p}_{t-s-h}\rangle$$
> 
> Let's focus on the first one.
>
> Firstly it's necessary to establish that "-h" offset acts as an individual rotation of each pair of coordinates $\forall k=\overline{1,d/2}$. Taking into account row-like nature of the vectors, one obtains:
> $$\begin{bmatrix}\sin\omega_k (t-h)\\ \cos \omega_k(t-h) \end{bmatrix}^T        \equiv \begin{bmatrix}\sin\omega_k t\cos\omega_k h - \sin\omega_k h\cos\omega_k t\\ \cos\omega_k t\cos\omega_k h + \sin\omega_k h\sin\omega_k t\end{bmatrix}^T       \equiv \Bigg[\underbrace{\begin{bmatrix}\cos\omega_k h&&-\sin\omega_k h\\\sin \omega_k h &&\cos \omega_k h \end{bmatrix}}_{\mathbf{R}_{k,h} \text{ - rotation on angle} +\omega_kh\text{ operator}} \begin{bmatrix}\sin\omega_k t\\ \cos \omega_k t\end{bmatrix}\Bigg]^T
$$
>> _Following the tradition outlined before, $\tau_t$ is the last generated token at the moment $t$, thus offset is negative. However, this is only conventional._
>
> Since each such operator is a rotation matrix, it's **orthogonal**, that is it's preserves norms and angles, hence
>
> $$\displaystyle\left\lVert \mathbf{R}_{k,h}\left( \begin{bmatrix}\sin\omega_k t\\ \cos \omega_k t\end{bmatrix} - \begin{bmatrix}\sin\omega_k (t-s)\\ \cos \omega_k (t-s)\end{bmatrix}\right) \right\rVert        \equiv \displaystyle\left\lVert \begin{bmatrix}\sin\omega_k t\\ \cos \omega_k t\end{bmatrix} - \begin{bmatrix}\sin\omega_k (t-s)\\ \cos \omega_k (t-s)\end{bmatrix} \right\rVert \tag{*}$$
> The whole action of these rotation submatrices can be represented by diagonal composition 
> $$\mathbf{R}_h = \operatorname{diag}[\mathbf R_{1,h}, \dots, \mathbf R_{d/2, h}] \in \mathbb R^{d\times d}$$ - this matrix is also orthogonal and rotates each $k$-th pair of coordinates of $\mathbf p$ vector. Hence it preserves norms and angles:
> $$\lVert \mathbf{p}_{t-h} - \mathbf{p}_{t-s-h}\rVert \equiv \lVert \mathbf R_h(\mathbf{p}_t - \mathbf{p}_{t-s})\rVert \equiv \lVert \mathbf{p}_{t} - \mathbf{p}_{t-s}\rVert$$
> <!--  Alternative last step:: Finally, since both distances $\lVert \mathbf{p}_ - \mathbf{p}_{t-s}\rVert$ and $\lVert \mathbf{p}_{t-h} - \mathbf{p}_{t-s-h}\rVert$ can be decomposed into sum of pair distance terms (*) (right and left respectively) over $k=1,...,d/2$, the original distances are equal as the sums of equal components. -->
> **QED**.
> 
> The second statement can be proved in the same manner.
> 

</body>
</details>
<p>


, this information is later diluted by **arbitrarily learnt** projection matrices  $\mathbf{W}_Q, \mathbf{W}_K$

</head>
<details>
  <summary>
    Formally
    <span class="icon"></span>
  </summary>
<body>

<!-- Let's tokens rowwise as $\mathbf{E}\in \mathbb R^{N\times d}$, and their corresponding positional encoding vectors as $\mathbf{P}\in \mathbb{R}^{N\times d}$. -->
<!-- $$(\mathbf{E}+\mathbf{P})\mathbf{W}_Q \mathbf{W}_K^T(\mathbf{E}+\mathbf{P})^T
=\mathbf{W}_Q(\mathbf{E}\mathbf{E}^T + \mathbf{E}\mathbf{P}^T + \mathbf{P}\mathbf{E}^T + \mathbf{p}_t\mathbf{p}_{t-s}^T)\mathbf{W}_K^T$$ -->

>If we consider pair of tokens such that $\tau_t$, which queries token $\tau_{t-s}$ as a key, inside the softmax operation one has: 
>
>$$\overbrace{(\mathbf{e}_t+\mathbf{p}_t)\mathbf{W}_Q}^{\mathbf{q}_t} \cdot(\overbrace{(\mathbf{e}_{t-s}+\mathbf{p}_{t-s})\mathbf{W}_K }^{\mathbf k_{t-s}})^T = (\mathbf{e}_t+\mathbf{p}_t)\mathbf{W}_Q \mathbf{W}_K^T(\mathbf{e}_{t-s}+\mathbf{p}_{t-s})^T$$
>
>Since projection matrices $\mathbf{W}_Q, \mathbf{W}_K$ are arbitrary, their product $\mathbf{W}_Q \mathbf{W}_K^T$ is generally not an orthogonal matrix, and thus does not preserve relative distances and dot products, that is
>$$\lVert \mathbf{p}_{t-h}\mathbf{W}_Q - \mathbf{W}_K^T\mathbf{p}_{t-s-h}\rVert \equiv \lVert \mathbf R_h\mathbf{p}_t\mathbf{W}_Q - \mathbf{W}_K^T\mathbf R_h\mathbf{p}_{t-s})\rVert \ne \lVert \mathbf{p}_{t}\mathbf{W}_Q - \mathbf{W}_K^T\mathbf{p}_{t-s}\rVert$$
>
>and
>
>$$\mathbf{p}_{t-h}\mathbf{W}_Q \mathbf{W}_K^T\mathbf{p}_{t-s-h} \equiv \mathbf R_h\mathbf{p}_t\mathbf{W}_Q \mathbf{W}_K^T\mathbf R_h\mathbf{p}_{t-s} \ne \mathbf{p}_{t}\mathbf{W}_Q \mathbf{W}_K^T\mathbf{p}_{t-s}$$

</body>
</details>


### RoPE

**<u>Rotary</u> Positional Embeddings (RoPE)**, introduced in [_"RoFormer: Enhanced Transformer..."_ (Jianlin et al., 2021)](https://arxiv.org/abs/2104.09864), and now being standard positional embedding, solves the above mentioned problem by applying rotation operator <u>after</u> projection matrices by <u>multiylying</u> the resulting vectors instead of adding the positional information.





# Sparse Attention
## Quest
### Attention Sinks
## Seer Attention
### 1.

# Further Optimizations
Speculative decoding, ...

# References & Further reading
References to the papers which ideas were represented during the course of this blog-post were given in the sections were they were introduced.

The following blog-posts provide a systematic introduction to the context of this blog-post, and hence a reader is encouraged to read them through to grasp a deeper understanding of the topic:

0. [**KV Cache & Flash Attention**](https://kvcache.cobanov.dev/), a blog of Rert Kabanov. This is a <u>high-level overview</u> of LLR inference optimisation techniques with nice visualisations.
1. [**Transformer Inference Optimization Toolset**](https://astralord.github.io/posts/transformer-inference-optimization-toolset/), _AstraBlog_. This is <u>in-depth review</u> of **arithmetic intensity** of attention computations, **Flash-Attention** and other attention techniques and their arithmetic memory-access/FLOPS tradeoffs.
2. 
